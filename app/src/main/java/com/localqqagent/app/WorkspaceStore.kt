package com.localqqagent.app

import android.Manifest
import android.app.Activity
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.DocumentsContract
import android.provider.Settings
import android.widget.Toast
import java.io.File

/** 公共存储权限、目录创建、SAF 目录映射和文件管理器跳转。 */
object WorkspaceStore {
    data class SelectionResult(val path: String?, val message: String)

    fun hasStorageAccess(context: Context): Boolean {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            Environment.isExternalStorageManager()
        } else {
            context.checkSelfPermission(Manifest.permission.WRITE_EXTERNAL_STORAGE) ==
                PackageManager.PERMISSION_GRANTED
        }
    }

    /** Android 11+ 跳转“所有文件访问权限”设置页；低版本由 Activity 申请运行时权限。 */
    fun openAllFilesAccessSettings(context: Context): Boolean {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R) return false
        val packageUri = Uri.parse("package:${context.packageName}")
        val intents = listOf(
            Intent(Settings.ACTION_MANAGE_APP_ALL_FILES_ACCESS_PERMISSION, packageUri),
            Intent(Settings.ACTION_MANAGE_ALL_FILES_ACCESS_PERMISSION),
        )
        for (intent in intents) {
            try {
                if (context !is Activity) intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                context.startActivity(intent)
                return true
            } catch (_: Exception) {
                // 尝试下一个系统设置入口
            }
        }
        return false
    }

    fun ensureDirectories(context: Context): Boolean {
        return try {
            val workspace = File(AgentConfig.workspaceDir(context))
            val models = File(AgentConfig.modelDir())
            (workspace.isDirectory || workspace.mkdirs()) &&
                (models.isDirectory || models.mkdirs()) &&
                workspace.isDirectory && models.isDirectory
        } catch (_: Exception) {
            false
        }
    }

    /**
     * 持久化 SAF 授权并把主存储目录映射为真实 POSIX 路径，作为 AGENT_WORKSPACE。
     * 不支持的文档提供方会明确返回错误，不会写死应用私有目录。
     */
    fun saveWorkspaceFromTreeUri(context: Context, treeUri: Uri): SelectionResult {
        val flags = Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION
        try {
            context.contentResolver.takePersistableUriPermission(treeUri, flags)
        } catch (e: SecurityException) {
            return SelectionResult(null, "无法持久化目录授权：${e.message ?: "权限被拒绝"}")
        }

        if (treeUri.authority != "com.android.externalstorage.documents") {
            return SelectionResult(
                null,
                "所选目录不是本机主存储目录（如网盘/第三方文档提供方），Python 子进程无法直接读写。请改选内部存储目录，或授予“所有文件访问权限”。",
            )
        }

        val documentId = try {
            DocumentsContract.getTreeDocumentId(treeUri)
        } catch (e: Exception) {
            return SelectionResult(null, "无法读取所选目录标识：${e.message ?: "未知错误"}")
        }
        val parts = documentId.split(":", limit = 2)
        val volume = parts[0]
        val relative = if (parts.size > 1) parts[1] else ""
        val volumeRoot = when {
            volume == "primary" -> "/storage/emulated/0"
            volume.isNotBlank() -> "/storage/$volume"
            else -> return SelectionResult(null, "无法识别所选存储卷：$documentId")
        }

        val segments = relative.split('/').filter { it.isNotBlank() }
        if (segments.any { it == ".." }) {
            return SelectionResult(null, "所选目录路径非法，拒绝使用。")
        }

        val mapped = try {
            File(volumeRoot, segments.joinToString(File.separator)).canonicalFile
        } catch (e: Exception) {
            return SelectionResult(null, "无法解析所选目录路径：${e.message}")
        }
        val canonicalRoot = File(volumeRoot).canonicalFile
        if (mapped != canonicalRoot && !mapped.path.startsWith(canonicalRoot.path + File.separator)) {
            return SelectionResult(null, "所选目录越出存储根目录，拒绝使用。")
        }

        AgentConfig.saveWorkspace(context, mapped.absolutePath, treeUri.toString())
        val permissionNote = if (!hasStorageAccess(context)) {
            "。注意：尚未授予“所有文件访问权限”，Python 子进程可能仍无法直接读写该目录，请点击“授权共享存储”。"
        } else {
            ""
        }
        return SelectionResult(mapped.absolutePath, "工作空间已设置为：${mapped.absolutePath}$permissionNote")
    }

    /** 跳转到系统文件管理器中的模型目录，方便手动替换 GGUF。 */
    fun openModelDirectory(context: Context): Boolean {
        val modelDir = AgentConfig.modelDir()
        runCatching { File(modelDir).mkdirs() }
        val prefix = "/storage/emulated/0/"
        if (modelDir.startsWith(prefix)) {
            val docId = "primary:" + modelDir.removePrefix(prefix)
            val uri = DocumentsContract.buildDocumentUri(
                "com.android.externalstorage.documents",
                docId,
            )
            val intent = Intent(Intent.ACTION_VIEW).apply {
                setDataAndType(uri, DocumentsContract.Document.MIME_TYPE_DIR)
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                if (context !is Activity) addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            try {
                context.startActivity(intent)
                return true
            } catch (_: Exception) {
                // 部分设备文件管理器不支持目录 URI，下面给出明确路径提示
            }
        }
        Toast.makeText(context, "请用文件管理器打开：$modelDir", Toast.LENGTH_LONG).show()
        return false
    }
}
