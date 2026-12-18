package com.localqqagent.app

import android.content.Context

/** 应用内路径、环境变量与凭证配置。 */
object AgentConfig {
    const val DEFAULT_WORKSPACE = "/storage/emulated/0/Download/LocalQQAgent/workspace"
    const val DEFAULT_MODEL_DIR = "/storage/emulated/0/Download/LocalQQAgent/models"
    const val DEFAULT_PORT = 8080
    const val MODEL_FILENAME = "qwen2.5-1.5b-instruct-q4_k_m.gguf"
    const val MODEL_URL =
        "https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/qwen2.5-1.5b-instruct-q4_k_m.gguf"

    private const val PREFS_NAME = "local_qq_agent"
    private const val KEY_WORKSPACE = "workspace_dir"
    private const val KEY_TREE_URI = "workspace_tree_uri"
    private const val KEY_QQ_APPID = "qq_appid"
    private const val KEY_QQ_SECRET = "qq_secret"

    private fun prefs(context: Context) =
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    private fun env(name: String): String? =
        System.getenv(name)?.trim()?.takeIf { it.isNotEmpty() }

    fun workspaceDir(context: Context): String =
        env("AGENT_WORKSPACE")
            ?: prefs(context).getString(KEY_WORKSPACE, null)?.takeIf { it.isNotBlank() }
            ?: DEFAULT_WORKSPACE

    fun modelDir(): String = env("MODEL_DIR") ?: DEFAULT_MODEL_DIR

    fun inferencePort(): Int =
        env("INFERENCE_PORT")?.toIntOrNull()?.takeIf { it in 1..65535 } ?: DEFAULT_PORT

    fun healthUrl(): String = "http://127.0.0.1:${inferencePort()}/health"

    fun reloadUrl(): String = "http://127.0.0.1:${inferencePort()}/v1/models/reload"

    fun qqAppId(context: Context): String =
        env("QQ_APPID") ?: prefs(context).getString(KEY_QQ_APPID, "").orEmpty()

    fun qqSecret(context: Context): String =
        env("QQ_SECRET") ?: prefs(context).getString(KEY_QQ_SECRET, "").orEmpty()

    fun saveQqCredentials(context: Context, appId: String, secret: String) {
        prefs(context).edit()
            .putString(KEY_QQ_APPID, appId.trim())
            .putString(KEY_QQ_SECRET, secret.trim())
            .apply()
    }

    fun saveWorkspace(context: Context, path: String, treeUri: String?) {
        prefs(context).edit()
            .putString(KEY_WORKSPACE, path)
            .putString(KEY_TREE_URI, treeUri)
            .apply()
    }

    fun workspaceTreeUri(context: Context): String? =
        prefs(context).getString(KEY_TREE_URI, null)
}
