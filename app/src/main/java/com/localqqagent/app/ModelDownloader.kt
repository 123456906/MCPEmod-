package com.localqqagent.app

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.isActive
import kotlinx.coroutines.withContext
import java.io.BufferedOutputStream
import java.io.File
import java.net.HttpURLConnection
import java.net.URL

/** 应用内原生下载 GGUF，不依赖外部工具；支持断点续传与 GGUF 校验。 */
object ModelDownloader {
    private const val BUFFER_SIZE = 256 * 1024

    data class Result(val success: Boolean, val message: String)

    fun hasValidGguf(modelDir: File): Boolean =
        modelDir.listFiles()?.any { isValidGguf(it) } == true

    fun isValidGguf(file: File): Boolean {
        if (!file.isFile || !file.name.endsWith(".gguf", ignoreCase = true)) return false
        return try {
            file.inputStream().use { input ->
                val magic = ByteArray(4)
                input.read(magic) == 4 && String(magic, Charsets.US_ASCII) == "GGUF"
            }
        } catch (_: Exception) {
            false
        }
    }

    suspend fun downloadIfNeeded(
        modelDir: File,
        onProgress: (String) -> Unit,
    ): Result = withContext(Dispatchers.IO) {
        if (hasValidGguf(modelDir)) return@withContext Result(true, "模型已存在")

        if (!modelDir.isDirectory && !modelDir.mkdirs()) {
            return@withContext Result(false, "无法创建模型目录：${modelDir.absolutePath}")
        }

        val target = File(modelDir, AgentConfig.MODEL_FILENAME)
        val part = File(modelDir, "${AgentConfig.MODEL_FILENAME}.part")
        if (target.exists() && !isValidGguf(target)) {
            target.delete()
        }
        val existing = if (part.exists()) part.length() else 0L
        var connection: HttpURLConnection? = null
        try {
            connection = (URL(AgentConfig.MODEL_URL).openConnection() as HttpURLConnection).apply {
                connectTimeout = 15_000
                readTimeout = 30_000
                instanceFollowRedirects = true
                useCaches = false
                setRequestProperty("User-Agent", "LocalQQAgent/0.2")
                if (existing > 0) setRequestProperty("Range", "bytes=$existing-")
            }
            val code = connection.responseCode
            if (code !in 200..299) {
                return@withContext Result(false, "模型下载失败：HTTP $code")
            }
            val append = existing > 0 && code == 206
            val start = if (append) existing else 0L
            if (!append && part.exists()) part.delete()
            val contentLength = connection.contentLengthLong
            val total = if (contentLength > 0) start + contentLength else -1L

            connection.inputStream.use { input ->
                BufferedOutputStream(part.outputStream(), BUFFER_SIZE).use { output ->
                    val buffer = ByteArray(BUFFER_SIZE)
                    var downloaded = start
                    var lastUpdate = 0L
                    while (true) {
                        if (!currentCoroutineContext().isActive) {
                            output.flush()
                            return@withContext Result(false, "模型下载已取消")
                        }
                        val read = input.read(buffer)
                        if (read < 0) break
                        output.write(buffer, 0, read)
                        downloaded += read
                        val now = System.currentTimeMillis()
                        if (now - lastUpdate >= 1000) {
                            lastUpdate = now
                            val mb = downloaded / (1024 * 1024)
                            if (total > 0) {
                                val percent = downloaded * 100 / total
                                val totalMb = total / (1024 * 1024)
                                onProgress("正在下载模型：$percent% ($mb / $totalMb MB)")
                            } else {
                                onProgress("正在下载模型：$mb MB")
                            }
                        }
                    }
                    output.flush()
                }
            }

            if (!isValidGguf(part)) {
                return@withContext Result(false, "模型校验失败：下载的文件不是有效 GGUF")
            }
            if (target.exists()) target.delete()
            if (!part.renameTo(target)) {
                part.copyTo(target, overwrite = true)
                part.delete()
            }
            onProgress("模型下载完成")
            Result(true, "模型下载完成")
        } catch (e: Exception) {
            if (!currentCoroutineContext().isActive) {
                Result(false, "模型下载已取消")
            } else {
                Result(false, "模型下载失败：${e.message ?: e.javaClass.simpleName}")
            }
        } finally {
            connection?.disconnect()
        }
    }
}
