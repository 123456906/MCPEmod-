package com.localqqagent.app

import android.Manifest
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalUriHandler
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.compose.LocalLifecycleOwner
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContent {
            LocalQQAgentTheme {
                MainScreen()
            }
        }
    }
}

@Composable
private fun LocalQQAgentTheme(content: @Composable () -> Unit) {
    MaterialTheme(
        colorScheme = lightColorScheme(
            primary = Color(0xFF1F6F5C),
            secondary = Color(0xFF3E6B8A),
            error = Color(0xFFB3261E),
        ),
        content = content,
    )
}

@Composable
private fun MainScreen() {
    val context = LocalContext.current
    val uriHandler = LocalUriHandler.current
    val lifecycleOwner = LocalLifecycleOwner.current
    val scope = rememberCoroutineScope()

    val engine by EngineService.state.collectAsState()
    var health by remember { mutableStateOf<InferenceClient.Health?>(null) }
    var hasAccess by remember { mutableStateOf(WorkspaceStore.hasStorageAccess(context)) }
    var workspacePath by remember { mutableStateOf(AgentConfig.workspaceDir(context)) }
    var appId by remember { mutableStateOf(AgentConfig.qqAppId(context)) }
    var secret by remember { mutableStateOf(AgentConfig.qqSecret(context)) }
    var actionMessage by remember { mutableStateOf("") }
    var reloading by remember { mutableStateOf(false) }

    val storagePermissionLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { granted ->
        hasAccess = WorkspaceStore.hasStorageAccess(context) || granted
        if (hasAccess) {
            WorkspaceStore.ensureDirectories(context)
            actionMessage = "共享存储权限已授予。"
        } else {
            actionMessage = "未授予共享存储权限，无法读写公共目录。"
        }
    }

    val notificationPermissionLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { }

    val directoryPicker = rememberLauncherForActivityResult(
        ActivityResultContracts.OpenDocumentTree(),
    ) { uri ->
        if (uri != null) {
            scope.launch {
                val result = withContext(Dispatchers.IO) {
                    WorkspaceStore.saveWorkspaceFromTreeUri(context, uri)
                }
                if (result.path != null) {
                    workspacePath = result.path
                    hasAccess = WorkspaceStore.hasStorageAccess(context)
                    WorkspaceStore.ensureDirectories(context)
                }
                actionMessage = result.message
            }
        }
    }

    LaunchedEffect(Unit) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            context.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            notificationPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
        }
    }

    LaunchedEffect(Unit) {
        while (isActive) {
            health = withContext(Dispatchers.IO) { InferenceClient.fetchHealth() }
            delay(2000)
        }
    }

    DisposableEffect(lifecycleOwner) {
        val observer = LifecycleEventObserver { _, event ->
            if (event == Lifecycle.Event.ON_RESUME) {
                hasAccess = WorkspaceStore.hasStorageAccess(context)
                workspacePath = AgentConfig.workspaceDir(context)
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
    }

    val reloadModel: () -> Unit = {
        if (!reloading) {
            reloading = true
            actionMessage = "正在重新扫描模型目录并加载模型..."
            scope.launch {
                val result = withContext(Dispatchers.IO) { InferenceClient.reloadModel() }
                actionMessage = result.message
                health = withContext(Dispatchers.IO) { InferenceClient.fetchHealth() }
                reloading = false
            }
        }
    }

    Surface(
        modifier = Modifier.fillMaxSize(),
        color = MaterialTheme.colorScheme.background,
    ) {
        Column(
            modifier = Modifier
                .fillMaxSize()
                .verticalScroll(rememberScrollState())
                .padding(16.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            Text(
                text = "Local QQ Agent",
                style = MaterialTheme.typography.headlineSmall,
                fontWeight = FontWeight.Bold,
            )
            Text(
                text = "本地 GGUF 推理 + QQ 官方机器人 WebSocket + 公共工作空间",
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )

            if (!hasAccess) {
                Card(
                    modifier = Modifier.fillMaxWidth(),
                    colors = CardDefaults.cardColors(
                        containerColor = MaterialTheme.colorScheme.errorContainer,
                    ),
                ) {
                    Column(
                        modifier = Modifier.padding(16.dp),
                        verticalArrangement = Arrangement.spacedBy(8.dp),
                    ) {
                        Text(
                            text = "需要共享存储访问权限",
                            fontWeight = FontWeight.Bold,
                            color = MaterialTheme.colorScheme.onErrorContainer,
                        )
                        Text(
                            text = "Python 子进程需要直接读写 ${AgentConfig.DEFAULT_WORKSPACE} 与 ${AgentConfig.DEFAULT_MODEL_DIR}。" +
                                "Android 11+ 请开启“所有文件访问权限”；Android 8–10 请授予存储权限。" +
                                "否则无法创建工作空间与模型文件，不会静默改用私有目录。",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onErrorContainer,
                        )
                        Button(
                            onClick = {
                                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                                    val opened = WorkspaceStore.openAllFilesAccessSettings(context)
                                    if (!opened) {
                                        actionMessage = "无法打开“所有文件访问权限”设置页，请手动到系统设置中为本应用开启。"
                                    } else {
                                        actionMessage = "请在系统设置中开启“所有文件访问权限”，返回应用后会自动刷新。"
                                    }
                                } else {
                                    storagePermissionLauncher.launch(Manifest.permission.WRITE_EXTERNAL_STORAGE)
                                }
                            },
                        ) {
                            Text("授权共享存储")
                        }
                    }
                }
            }

            StatusCard(title = "引擎与 QQ Bot 状态") {
                Text("引擎：${if (engine.running) "运行中" else "未运行"}")
                Text(
                    "QQ Bot：" + when {
                        !engine.running -> "未运行"
                        engine.qqConnected -> "已连接（QQ 官方 WebSocket）"
                        engine.qqBotProcessAlive -> "进程已启动，连接中..."
                        else -> "未连接 / 进程未运行"
                    },
                )
                if (engine.message.isNotBlank()) {
                    Text(
                        text = engine.message,
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                }
            }

            StatusCard(title = "本地推理服务健康状态") {
                val healthOk = health?.modelLoaded == true
                val healthStatus = when {
                    health == null -> "未连接（127.0.0.1:${AgentConfig.inferencePort()}）"
                    healthOk -> "正常：模型已加载"
                    health?.status == "loading" -> "模型加载中..."
                    health?.status == "error" -> "错误：模型未就绪"
                    else -> "状态：${health?.status ?: "unknown"}"
                }
                Text(
                    text = healthStatus,
                    fontWeight = FontWeight.Medium,
                    color = if (healthOk) Color(0xFF1B7F3B) else MaterialTheme.colorScheme.error,
                )
                Text("当前模型：${health?.model ?: "—"}")
                Text(
                    text = "模型目录：${health?.modelDir ?: AgentConfig.modelDir()}",
                    style = MaterialTheme.typography.bodySmall,
                )
                if (health?.detail?.isNotBlank() == true) {
                    Text(
                        text = health?.detail.orEmpty(),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                }
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    OutlinedButton(
                        onClick = reloadModel,
                        enabled = !reloading,
                        modifier = Modifier.weight(1f),
                    ) {
                        Text(if (reloading) "重新加载中..." else "重新加载模型")
                    }
                    OutlinedButton(
                        onClick = { WorkspaceStore.openModelDirectory(context) },
                        modifier = Modifier.weight(1f),
                    ) {
                        Text("打开模型目录")
                    }
                }
            }

            if (health?.status == "error" && health?.detail?.isNotBlank() == true) {
                Card(
                    modifier = Modifier.fillMaxWidth(),
                    colors = CardDefaults.cardColors(
                        containerColor = MaterialTheme.colorScheme.secondaryContainer,
                    ),
                ) {
                    Column(
                        modifier = Modifier.padding(16.dp),
                        verticalArrangement = Arrangement.spacedBy(8.dp),
                    ) {
                        Text("模型缺失或加载失败", fontWeight = FontWeight.Bold)
                        Text(
                            text = "首次启动会自动调用 download_model.py 下载约 1 GB 的 " +
                                "${AgentConfig.MODEL_FILENAME}。若自动下载不可用，可手动下载后放入模型目录，再点击“重新加载模型”。",
                            style = MaterialTheme.typography.bodySmall,
                        )
                        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                            Button(onClick = { uriHandler.openUri(AgentConfig.MODEL_URL) }) {
                                Text("打开 Hugging Face 链接")
                            }
                            TextButton(onClick = { WorkspaceStore.openModelDirectory(context) }) {
                                Text("打开模型目录")
                            }
                        }
                    }
                }
            }

            StatusCard(title = "工作空间目录") {
                Text(
                    text = workspacePath,
                    style = MaterialTheme.typography.bodySmall,
                )
                Text(
                    text = "选择工作空间目录后会用系统目录选择器授权并持久化，映射为主存储真实路径作为 AGENT_WORKSPACE。",
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
                OutlinedButton(
                    onClick = { directoryPicker.launch(null) },
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Text("选择工作空间目录")
                }
            }

            StatusCard(title = "运行控制") {
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    Button(
                        onClick = {
                            when {
                                !hasAccess -> {
                                    actionMessage = "需要共享存储访问权限：请先点击上方“授权共享存储”。"
                                }
                                appId.isBlank() || secret.isBlank() -> {
                                    actionMessage = "请先填写 QQ AppID 和 AppSecret（仅保存在本机，并作为环境变量传给 QQ Bot）。"
                                }
                                !WorkspaceStore.ensureDirectories(context) -> {
                                    actionMessage = "无法创建公共工作空间或模型目录，请检查共享存储权限与所选目录。"
                                }
                                else -> {
                                    actionMessage = "正在拉起前台服务..."
                                    EngineService.start(context)
                                }
                            }
                        },
                        enabled = !engine.running,
                        modifier = Modifier.weight(1f),
                    ) {
                        Text("启动引擎")
                    }
                    OutlinedButton(
                        onClick = {
                            EngineService.stop(context)
                            actionMessage = "正在停止引擎..."
                        },
                        enabled = engine.running,
                        modifier = Modifier.weight(1f),
                    ) {
                        Text("停止")
                    }
                }
            }

            StatusCard(title = "QQ 机器人凭证") {
                Text(
                    text = "Python 侧只从环境变量 QQ_APPID、QQ_SECRET 读取凭证；这里填写的内容仅保存在本机，由 Foreground Service 注入子进程环境，不硬编码到代码中。",
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
                OutlinedTextField(
                    value = appId,
                    onValueChange = {
                        appId = it
                        AgentConfig.saveQqCredentials(context, it, secret)
                    },
                    label = { Text("QQ AppID") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                OutlinedTextField(
                    value = secret,
                    onValueChange = {
                        secret = it
                        AgentConfig.saveQqCredentials(context, appId, it)
                    },
                    label = { Text("QQ AppSecret") },
                    singleLine = true,
                    visualTransformation = PasswordVisualTransformation(),
                    modifier = Modifier.fillMaxWidth(),
                )
            }

            if (actionMessage.isNotBlank()) {
                StatusCard(title = "操作提示") {
                    Text(actionMessage, style = MaterialTheme.typography.bodySmall)
                }
            }

            StatusCard(title = "公共目录") {
                Text("工作空间：${AgentConfig.DEFAULT_WORKSPACE}")
                Text("模型目录：${AgentConfig.DEFAULT_MODEL_DIR}")
                Text(
                    text = "可用文件管理器直接修改 workspace/memory/MEMORY.md、USER.md 与 workspace/state/ACTIVE.md。",
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
            }

            Spacer(modifier = Modifier.height(8.dp))
        }
    }
}

@Composable
private fun StatusCard(title: String, content: @Composable () -> Unit) {
    Card(modifier = Modifier.fillMaxWidth()) {
        Column(
            modifier = Modifier.padding(16.dp),
            verticalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            Text(
                text = title,
                style = MaterialTheme.typography.titleMedium,
                fontWeight = FontWeight.Bold,
            )
            content()
        }
    }
}
