package com.localqqagent.app

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.util.Log
import com.chaquo.python.PyObject
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import org.json.JSONObject
import java.io.File

/** 引擎运行状态，供 Compose 界面直接订阅。 */
data class EngineState(
    val running: Boolean = false,
    val inferenceProcessAlive: Boolean = false,
    val qqBotProcessAlive: Boolean = false,
    val qqConnected: Boolean = false,
    val message: String = "未启动",
)

/**
 * Foreground Service：在应用进程内通过 Chaquopy 启动内嵌 Python 推理服务与 QQ Bot，
 * 用户只需安装 APK，无需 Termux 或手动配置 Python 环境。
 */
class EngineService : Service() {
    companion object {
        private const val TAG = "EngineService"
        private const val CHANNEL_ID = "local_qq_agent_engine"
        private const val NOTIFICATION_ID = 1001

        private val _state = MutableStateFlow(EngineState())
        val state: StateFlow<EngineState> = _state.asStateFlow()

        fun start(context: android.content.Context) {
            val intent = Intent(context, EngineService::class.java)
            context.startForegroundService(intent)
        }

        fun stop(context: android.content.Context) {
            context.stopService(Intent(context, EngineService::class.java))
        }
    }

    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var startJob: Job? = null
    private var statusJob: Job? = null
    private var runner: PyObject? = null

    @Volatile
    private var isRunning = false

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        createNotificationChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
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
        statusJob?.cancel()
        val activeRunner = runner
        runner = null
        if (activeRunner != null) {
            // stop_all 会等待 HTTP/Bot 线程退出，放到后台线程避免阻塞主线程
            Thread {
                try {
                    activeRunner.callAttr("stop_all")
                } catch (e: Exception) {
                    Log.w(TAG, "停止内嵌 Python 服务时出现异常", e)
                }
            }.apply {
                isDaemon = true
                name = "engine-python-stop"
                start()
            }
        }
        serviceScope.cancel()
        _state.value = EngineState(running = false, message = "已停止")
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N) {
            stopForeground(STOP_FOREGROUND_REMOVE)
        }
        super.onDestroy()
    }

    private suspend fun startEngine() {
        try {
            publish(message = "正在检查公共存储目录...")
            if (!WorkspaceStore.ensureDirectories(this)) {
                publish(message = "无法创建公共存储目录，请授予共享存储/所有文件访问权限后重试。")
                return
            }

            publish(message = "正在启动应用内 Python 运行时...")
            val python = try {
                if (!Python.isStarted()) {
                    Python.start(AndroidPlatform(applicationContext))
                }
                Python.getInstance()
            } catch (e: Exception) {
                Log.e(TAG, "内嵌 Python 初始化失败", e)
                publish(message = "应用内 Python 运行时初始化失败：${e.message ?: e.javaClass.simpleName}")
                return
            }

            val module = try {
                python.getModule("agent_runner")
            } catch (e: Exception) {
                Log.e(TAG, "加载 agent_runner 失败", e)
                publish(message = "加载内嵌 Python 模块失败：${e.message ?: e.javaClass.simpleName}")
                return
            }
            runner = module
            module.callAttr(
                "configure",
                AgentConfig.workspaceDir(this),
                AgentConfig.modelDir(),
                AgentConfig.inferencePort().toString(),
                AgentConfig.qqAppId(this).trim(),
                AgentConfig.qqSecret(this).trim(),
                applicationInfo.nativeLibraryDir ?: "",
            )

            val modelDir = File(AgentConfig.modelDir())
            if (!ModelDownloader.hasValidGguf(modelDir)) {
                publish(message = "未找到模型，正在应用内自动下载（约 1 GB）...")
                val result = ModelDownloader.downloadIfNeeded(modelDir) { progress ->
                    publish(message = progress)
                }
                if (!isRunning) return
                if (!result.success) {
                    publish(message = "${result.message}；可手动放置 GGUF 后点击“重新加载模型”。")
                }
            }
            if (!isRunning) return

            publish(message = "正在启动本地推理服务...")
            module.callAttr("start_inference")
            _state.update { it.copy(inferenceProcessAlive = true) }
            statusJob = serviceScope.launch { pollRunnerStatus(module) }

            val inferenceReady = waitForInference(module)
            if (!isRunning) return
            if (inferenceReady) {
                publish(message = "本地推理服务已启动，正在检查 QQ 配置...")
            } else {
                val status = readRunnerStatus(module)
                val detail = status?.optString("inference_error").orEmpty()
                publish(
                    message = if (detail.isNotBlank()) {
                        "本地推理服务启动失败：$detail"
                    } else {
                        "本地推理服务未在预期时间内就绪，请稍后查看健康状态。"
                    },
                )
            }

            val appId = AgentConfig.qqAppId(this).trim()
            val secret = AgentConfig.qqSecret(this).trim()
            if (appId.isEmpty() || secret.isEmpty()) {
                publish(message = "推理服务已启动；请填写 QQ AppID 和 AppSecret 后重启引擎以连接 QQ。")
                return
            }

            publish(message = "正在启动 QQ Bot（官方 WebSocket 模式）...")
            module.callAttr("start_qq_bot")
            _state.update { it.copy(qqBotProcessAlive = true, qqConnected = false) }
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            if (isRunning) {
                Log.e(TAG, "引擎启动失败", e)
                publish(message = "引擎启动失败：${e.message ?: e.javaClass.simpleName}")
            }
        }
    }

    private suspend fun waitForInference(module: PyObject): Boolean {
        val deadline = System.currentTimeMillis() + 25_000L
        while (isRunning && currentCoroutineContext().isActive && System.currentTimeMillis() < deadline) {
            if (InferenceClient.fetchHealth() != null) return true
            val status = readRunnerStatus(module)
            if (status != null &&
                !status.optBoolean("inference_running", false) &&
                status.optString("inference_error").isNotBlank()
            ) {
                return false
            }
            delay(300)
        }
        return false
    }

    private suspend fun pollRunnerStatus(module: PyObject) {
        var inferenceSeen = false
        var qqSeen = false
        while (isRunning && currentCoroutineContext().isActive) {
            val status = readRunnerStatus(module)
            if (status != null) {
                val inferenceAlive = status.optBoolean("inference_running", false)
                val inferenceError = status.optString("inference_error")
                val qqAlive = status.optBoolean("qq_running", false)
                val qqReady = status.optBoolean("qq_ready", false)
                val qqError = status.optString("qq_error")
                if (inferenceAlive) inferenceSeen = true
                if (qqAlive) qqSeen = true

                _state.update { current ->
                    var message = current.message
                    if (inferenceError.isNotBlank() && !inferenceAlive) {
                        message = "本地推理服务错误：$inferenceError"
                    } else if (qqReady) {
                        message = "QQ Bot 已连接（官方 WebSocket）"
                    } else if (qqError.isNotBlank() && !qqReady) {
                        message = "QQ Bot 错误：$qqError"
                    } else if (inferenceSeen && !inferenceAlive && !inferenceError.isNotBlank()) {
                        message = "本地推理服务已停止。"
                    } else if (qqSeen && !qqAlive) {
                        message = "QQ Bot 已退出，请检查 QQ 凭证或网络后重启引擎。"
                    }
                    current.copy(
                        inferenceProcessAlive = inferenceAlive,
                        qqBotProcessAlive = qqAlive,
                        qqConnected = qqReady,
                        message = message,
                    )
                }
                if (qqReady) updateNotification("本地推理运行中，QQ Bot 已连接")
            }
            delay(1000)
        }
    }

    private fun readRunnerStatus(module: PyObject): JSONObject? {
        return try {
            JSONObject(module.callAttr("get_status").toString())
        } catch (e: Exception) {
            Log.w(TAG, "读取内嵌服务状态失败", e)
            null
        }
    }

    private fun publish(message: String? = null) {
        _state.update { current ->
            current.copy(message = message ?: current.message)
        }
        if (isRunning) {
            updateNotification(_state.value.message)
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
            // 通知更新失败不影响引擎
        }
    }
}
