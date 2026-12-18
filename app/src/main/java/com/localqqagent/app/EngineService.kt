package com.localqqagent.app

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.util.Log
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import java.io.File
import java.util.concurrent.TimeUnit

/** 引擎运行状态，供 Compose 界面直接订阅。 */
data class EngineState(
    val running: Boolean = false,
    val inferenceProcessAlive: Boolean = false,
    val qqBotProcessAlive: Boolean = false,
    val qqConnected: Boolean = false,
    val message: String = "未启动",
)

/**
 * Foreground Service：托管本地推理服务与 QQ Bot 服务进程，并注入工作空间/模型/凭证环境变量。
 * 这些 Python 子进程统一把工作空间和模型放在公共 Download 目录。
 */
class EngineService : Service() {
    companion object {
        private const val TAG = "EngineService"
        private const val ACTION_START = "com.localqqagent.app.action.START"
        private const val CHANNEL_ID = "local_qq_agent_engine"
        private const val NOTIFICATION_ID = 1001

        private val _state = MutableStateFlow(EngineState())
        val state: StateFlow<EngineState> = _state.asStateFlow()

        fun start(context: Context) {
            val intent = Intent(context, EngineService::class.java).setAction(ACTION_START)
            context.startForegroundService(intent)
        }

        fun stop(context: Context) {
            context.stopService(Intent(context, EngineService::class.java))
        }
    }

    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var inferenceProcess: Process? = null
    private var qqBotProcess: Process? = null
    private var downloadProcess: Process? = null
    private var startJob: Job? = null

    @Volatile
    private var isRunning = false

    @Volatile
    private var lastQqLogLine = ""

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        createNotificationChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == "com.localqqagent.app.action.STOP") {
            stopSelf()
            return START_NOT_STICKY
        }
        startForegroundCompat(buildNotification("本地引擎启动中..."))
        if (!isRunning) {
            isRunning = true
            _state.value = EngineState(running = true, message = "正在启动引擎...")
            startJob = serviceScope.launch { startEngine() }
        }
        return START_NOT_STICKY
    }

    override fun onDestroy() {
        isRunning = false
        startJob?.cancel()
        terminate(downloadProcess)
        downloadProcess = null
        terminate(qqBotProcess)
        qqBotProcess = null
        terminate(inferenceProcess)
        inferenceProcess = null
        serviceScope.cancel()
        _state.value = EngineState(running = false, message = "已停止")
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N) {
            stopForeground(STOP_FOREGROUND_REMOVE)
        }
        super.onDestroy()
    }

    private fun startEngine() {
        try {
            publish(message = "正在准备工作空间与模型目录...")
            if (!WorkspaceStore.ensureDirectories(this)) {
                publish(
                    message = "无法创建公共存储目录，请授予共享存储/所有文件访问权限后重试。",
                )
                return
            }

            val scriptsDir = extractPythonAssets()
            val python = findPython(scriptsDir)
            if (python == null) {
                publish(
                    message = "未找到可执行的 Python 解释器：请安装可用的 Python（如 Termux，或随 APK 打包到 files/python），并确保已安装 pylolm 与 qqbot-sdk。",
                )
                return
            }

            val env = buildEnvironment(scriptsDir)
            val modelDir = File(AgentConfig.modelDir())
            if (!hasValidGguf(modelDir)) {
                publish(message = "未找到模型，正在通过 download_model.py 自动下载（约 1 GB）...")
                val ok = runDownload(python, scriptsDir, env)
                if (!isRunning) return
                if (ok) {
                    publish(message = "模型下载完成，正在启动本地推理服务...")
                } else {
                    publish(message = "模型下载失败或未完成，可稍后手动放置 GGUF 并点击“重新加载模型”。")
                }
            }

            if (!isRunning) return
            publish(message = "正在启动本地推理服务...")
            val inference = ProcessBuilder(
                python,
                "-u",
                File(scriptsDir, "inference_server.py").absolutePath,
            )
                .directory(scriptsDir)
                .redirectErrorStream(true)
                .apply { environment().putAll(env) }
                .start()
            inferenceProcess = inference
            _state.update { it.copy(inferenceProcessAlive = true) }
            startOutputReader(inference, "inference") { line ->
                Log.i(TAG, "[inference] $line")
            }
            startExitWatcher(inference, "inference") { code ->
                if (isRunning) {
                    publish(
                        inferenceAlive = false,
                        message = "本地推理服务已退出（代码 $code），请检查日志或重新启动引擎。",
                    )
                }
            }

            if (!waitForInference()) {
                if (isRunning) {
                    publish(message = "本地推理服务未在预期时间内就绪，请稍后查看健康状态。")
                }
            } else {
                publish(message = "本地推理服务已启动，正在检查 QQ 配置...")
            }
            if (!isRunning) return

            val appId = AgentConfig.qqAppId(this).trim()
            val secret = AgentConfig.qqSecret(this).trim()
            if (appId.isEmpty() || secret.isEmpty()) {
                publish(
                    message = "推理服务已启动；请填写 QQ AppID 和 AppSecret 后重启引擎以连接 QQ。",
                )
                return
            }

            lastQqLogLine = ""
            publish(message = "正在启动 QQ Bot（官方 WebSocket 模式）...")
            val bot = ProcessBuilder(
                python,
                "-u",
                File(scriptsDir, "qq_bot.py").absolutePath,
            )
                .directory(scriptsDir)
                .redirectErrorStream(true)
                .apply { environment().putAll(env) }
                .start()
            qqBotProcess = bot
            _state.update { it.copy(qqBotProcessAlive = true, qqConnected = false) }
            startOutputReader(bot, "qq") { line ->
                lastQqLogLine = line
                Log.i(TAG, "[qq] $line")
                if (line.contains("QQ Bot 已连接") || line.contains("WebSocket READY")) {
                    publish(qqConnected = true, message = "QQ Bot 已连接（官方 WebSocket）")
                }
            }
            startExitWatcher(bot, "qq") { code ->
                if (isRunning) {
                    val detail = lastQqLogLine.takeIf { it.isNotBlank() }?.let { "：$it" }.orEmpty()
                    publish(
                        qqAlive = false,
                        qqConnected = false,
                        message = "QQ Bot 已退出（代码 $code）$detail",
                    )
                }
            }
        } catch (e: Exception) {
            if (isRunning) {
                Log.e(TAG, "引擎启动失败", e)
                publish(message = "引擎启动失败：${e.message ?: e.javaClass.simpleName}")
            }
        }
    }

    private fun extractPythonAssets(): File {
        val targetDir = File(filesDir, "python")
        if (!targetDir.isDirectory && !targetDir.mkdirs()) {
            throw IllegalStateException("无法创建脚本目录：${targetDir.absolutePath}")
        }
        val assetNames = listOf(
            "workspace.py",
            "inference_server.py",
            "qq_bot.py",
            "download_model.py",
        )
        for (name in assetNames) {
            assets.open(name).use { input ->
                File(targetDir, name).outputStream().use { output ->
                    input.copyTo(output)
                }
            }
        }
        return targetDir
    }

    private fun findPython(scriptsDir: File): String? {
        val candidates = listOfNotNull(
            System.getenv("AGENT_PYTHON")?.trim()?.takeIf { it.isNotEmpty() },
            File(scriptsDir, "bin/python3").absolutePath,
            File(filesDir, "python/bin/python3").absolutePath,
            "/data/data/com.termux/files/usr/bin/python3",
            "python3",
        )
        return candidates.firstOrNull { canExecute(it) }
    }

    private fun canExecute(command: String): Boolean {
        return try {
            if (command.contains('/') && !File(command).canExecute()) return false
            val probe = ProcessBuilder(command, "--version")
                .redirectErrorStream(true)
                .start()
            val finished = probe.waitFor(2, TimeUnit.SECONDS)
            if (!finished) probe.destroyForcibly()
            finished && probe.exitValue() == 0
        } catch (_: Exception) {
            false
        }
    }

    private fun buildEnvironment(scriptsDir: File): Map<String, String> {
        val env = linkedMapOf(
            "AGENT_WORKSPACE" to AgentConfig.workspaceDir(this),
            "MODEL_DIR" to AgentConfig.modelDir(),
            "INFERENCE_PORT" to AgentConfig.inferencePort().toString(),
            "PYTHONPATH" to scriptsDir.absolutePath,
            "PYTHONUNBUFFERED" to "1",
        )
        AgentConfig.qqAppId(this).trim().takeIf { it.isNotEmpty() }?.let { env["QQ_APPID"] = it }
        AgentConfig.qqSecret(this).trim().takeIf { it.isNotEmpty() }?.let { env["QQ_SECRET"] = it }
        return env
    }

    private fun hasValidGguf(modelDir: File): Boolean {
        val files = modelDir.listFiles() ?: return false
        return files.any { file ->
            if (!file.isFile || !file.name.endsWith(".gguf", ignoreCase = true)) return@any false
            try {
                file.inputStream().use { input ->
                    val magic = ByteArray(4)
                    input.read(magic) == 4 && String(magic, Charsets.US_ASCII) == "GGUF"
                }
            } catch (_: Exception) {
                false
            }
        }
    }

    private fun runDownload(python: String, scriptsDir: File, env: Map<String, String>): Boolean {
        var process: Process? = null
        return try {
            val started = ProcessBuilder(
                python,
                "-u",
                File(scriptsDir, "download_model.py").absolutePath,
            )
                .directory(scriptsDir)
                .redirectErrorStream(true)
                .apply { environment().putAll(env) }
                .start()
            process = started
            downloadProcess = started
            started.inputStream.bufferedReader().useLines { lines ->
                lines.forEach { line ->
                    Log.i(TAG, "[download] $line")
                    if (line.contains("下载失败") || line.contains("校验失败") || line.contains("错误")) {
                        publish(message = line.take(160))
                    }
                }
            }
            val code = started.waitFor()
            code == 0
        } catch (e: Exception) {
            if (isRunning) Log.e(TAG, "模型下载失败", e)
            false
        } finally {
            terminate(process)
            downloadProcess = null
        }
    }

    private fun waitForInference(): Boolean {
        val deadline = System.currentTimeMillis() + 20_000L
        while (isRunning && System.currentTimeMillis() < deadline) {
            val process = inferenceProcess
            if (process == null || !process.isAlive) return false
            if (InferenceClient.fetchHealth() != null) return true
            try {
                Thread.sleep(300)
            } catch (_: InterruptedException) {
                return false
            }
        }
        return false
    }

    private fun startOutputReader(process: Process, tag: String, onLine: (String) -> Unit) {
        Thread {
            try {
                process.inputStream.bufferedReader().useLines { lines ->
                    lines.forEach { line -> onLine(line) }
                }
            } catch (_: Exception) {
                if (isRunning) Log.w(TAG, "读取 $tag 输出结束或失败")
            }
        }.apply {
            isDaemon = true
            name = "engine-$tag-output"
            start()
        }
    }

    private fun startExitWatcher(process: Process, tag: String, onExit: (Int) -> Unit) {
        Thread {
            val code = try {
                process.waitFor()
            } catch (_: Exception) {
                -1
            }
            Log.i(TAG, "$tag 进程退出：$code")
            onExit(code)
        }.apply {
            isDaemon = true
            name = "engine-$tag-exit"
            start()
        }
    }

    private fun publish(
        message: String? = null,
        inferenceAlive: Boolean? = null,
        qqAlive: Boolean? = null,
        qqConnected: Boolean? = null,
    ) {
        _state.update { current ->
            current.copy(
                inferenceProcessAlive = inferenceAlive ?: current.inferenceProcessAlive,
                qqBotProcessAlive = qqAlive ?: current.qqBotProcessAlive,
                qqConnected = qqConnected ?: current.qqConnected,
                message = message ?: current.message,
            )
        }
        if (isRunning) {
            updateNotification(_state.value.message)
        }
    }

    private fun terminate(process: Process?) {
        if (process == null) return
        try {
            process.destroy()
            if (!process.waitFor(1, TimeUnit.SECONDS)) {
                process.destroyForcibly()
            }
        } catch (_: Exception) {
            try {
                process.destroyForcibly()
            } catch (_: Exception) {
                // 忽略清理异常
            }
        }
    }

    private fun createNotificationChannel() {
        val manager = getSystemService(NotificationManager::class.java)
        val channel = NotificationChannel(
            CHANNEL_ID,
            "本地引擎",
            NotificationManager.IMPORTANCE_LOW,
        ).apply {
            description = "Local QQ Agent 本地推理与 QQ Bot 运行状态"
        }
        manager.createNotificationChannel(channel)
    }

    private fun buildNotification(text: String): Notification {
        val intent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val pendingIntent = PendingIntent.getActivity(
            this,
            0,
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        return Notification.Builder(this, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.ic_dialog_info)
            .setContentTitle("Local QQ Agent")
            .setContentText(text.take(80))
            .setOngoing(true)
            .setContentIntent(pendingIntent)
            .build()
    }

    private fun startForegroundCompat(notification: Notification) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                NOTIFICATION_ID,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC,
            )
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }
    }

    private fun updateNotification(text: String) {
        try {
            val manager = getSystemService(NotificationManager::class.java)
            manager.notify(NOTIFICATION_ID, buildNotification(text))
        } catch (_: Exception) {
            // 通知更新失败不影响引擎进程
        }
    }
}
