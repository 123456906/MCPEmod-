package com.localqqagent.app

import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

/** Android 侧只通过 HTTP 访问 127.0.0.1 推理服务，不调用 Python 底层 API。 */
object InferenceClient {
    data class Health(
        val status: String,
        val modelLoaded: Boolean,
        val model: String?,
        val modelDir: String?,
        val detail: String?,
    )

    data class ReloadResult(
        val success: Boolean,
        val health: Health?,
        val message: String,
    )

    fun fetchHealth(): Health? {
        var connection: HttpURLConnection? = null
        return try {
            connection = (URL(AgentConfig.healthUrl()).openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                connectTimeout = 1500
                readTimeout = 2000
                useCaches = false
            }
            if (connection.responseCode !in 200..299) return null
            val text = connection.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
            parseHealth(JSONObject(text))
        } catch (_: Exception) {
            null
        } finally {
            connection?.disconnect()
        }
    }

    fun reloadModel(): ReloadResult {
        var connection: HttpURLConnection? = null
        return try {
            connection = (URL(AgentConfig.reloadUrl()).openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                connectTimeout = 3000
                readTimeout = 180_000
                doOutput = true
                useCaches = false
                setFixedLengthStreamingMode(0)
            }
            connection.outputStream.use { }
            val code = connection.responseCode
            val stream = if (code in 200..299) connection.inputStream else connection.errorStream
            val text = stream?.bufferedReader(Charsets.UTF_8)?.use { it.readText() }.orEmpty()
            val json = runCatching { JSONObject(text) }.getOrNull()
            val health = json?.let { parseHealth(it) }
            val success = code in 200..299 && health?.status == "ok"
            val errorMessage = json?.optJSONObject("error")?.optString("message").orEmpty()
            val message = when {
                success -> "模型已重新加载：${health?.model ?: AgentConfig.MODEL_FILENAME}"
                health?.detail?.isNotBlank() == true -> health!!.detail!!
                errorMessage.isNotBlank() -> errorMessage
                else -> "重新加载失败（HTTP $code）"
            }
            ReloadResult(success, health, message)
        } catch (e: Exception) {
            ReloadResult(false, null, "无法连接本地推理服务：${e.message ?: e.javaClass.simpleName}")
        } finally {
            connection?.disconnect()
        }
    }

    private fun parseHealth(json: JSONObject): Health {
        fun nullableString(key: String): String? =
            if (json.isNull(key)) null else json.optString(key).takeIf { it.isNotBlank() }

        return Health(
            status = json.optString("status", "unknown"),
            modelLoaded = json.optBoolean("model_loaded", false),
            model = nullableString("model"),
            modelDir = nullableString("model_dir"),
            detail = nullableString("detail"),
        )
    }
}
