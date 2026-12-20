package com.answerly.app

import org.json.JSONArray
import org.json.JSONObject

object TaskContent {
    const val MAX_IMAGES = 5
    const val MAX_IMAGE_BYTES = 10 * 1024 * 1024
    const val MAX_TOTAL_IMAGE_BYTES = 10 * 1024 * 1024
    const val IMAGE_PLACEHOLDER = "[图片]"
    const val MAX_PREVIEW_CHARS = 160

    private val whitespace = Regex("\\s+")

    fun contentSummary(content: Any?, maxChars: Int = 100): String {
        val text = when (content) {
            null, JSONObject.NULL -> ""
            is String -> content
            is JSONArray -> (0 until content.length()).mapNotNull { index ->
                val item = content.optJSONObject(index) ?: return@mapNotNull null
                when (item.optString("type")) {
                    "text" -> item.optString("text")
                    "image", "image_url" -> IMAGE_PLACEHOLDER
                    else -> ""
                }
            }.joinToString(" ")
            is JSONObject -> {
                val nested = contentSummary(content.opt("content"), maxChars)
                nested.ifEmpty { content.optString("text", "") }
            }
            else -> ""
        }
        return text.replace(whitespace, " ").trim().take(maxChars)
    }

    fun taskSummary(task: JSONObject, fallback: String): String {
        val preview = task.optString("preview", "").trim()
        if (preview.isNotEmpty()) {
            return preview.replace(whitespace, " ").trim().take(MAX_PREVIEW_CHARS)
        }
        val messages = task.optJSONArray("messages") ?: return fallback
        if (messages.length() == 0) return fallback
        val last = messages.optJSONObject(messages.length() - 1) ?: return fallback
        val role = last.optString("role", "user")
        val body = contentSummary(last.opt("content"), 100)
        val summary = "$role: $body".trim()
        return summary.ifEmpty { fallback }.take(MAX_PREVIEW_CHARS)
    }

    fun countImages(task: JSONObject): Int {
        val messages = task.optJSONArray("messages") ?: return 0
        var count = 0
        for (index in 0 until messages.length()) {
            val message = messages.optJSONObject(index) ?: continue
            val content = message.opt("content")
            if (content is JSONArray) {
                for (partIndex in 0 until content.length()) {
                    val part = content.optJSONObject(partIndex) ?: continue
                    if (part.optString("type") in setOf("image", "image_url")) count++
                }
            }
        }
        return count
    }

    fun sanitizeForDisplay(task: JSONObject, maxLength: Int = 30_000): String {
        val sanitized = sanitizeValue(null, task)
        val rendered = (sanitized as? JSONObject)?.toString(2) ?: task.toString()
        if (rendered.length <= maxLength) return rendered
        return rendered.take(maxLength) + "\n…（已截断，共 ${rendered.length} 字符）"
    }

    private fun sanitizeValue(key: String?, value: Any?): Any? = when (value) {
        null, JSONObject.NULL -> JSONObject.NULL
        is JSONObject -> JSONObject().also { copy ->
            val keys = value.keys()
            while (keys.hasNext()) {
                val childKey = keys.next()
                copy.put(childKey, sanitizeValue(childKey, value.opt(childKey)))
            }
        }
        is JSONArray -> JSONArray().also { copy ->
            for (index in 0 until value.length()) {
                copy.put(sanitizeValue(null, value.opt(index)))
            }
        }
        is String -> sanitizeString(key, value)
        else -> value
    }

    private fun sanitizeString(key: String?, value: String): String {
        val normalizedKey = key?.lowercase().orEmpty()
        if (normalizedKey == "data" || normalizedKey == "base64") {
            return "<base64 已省略：${value.length} 字符>"
        }
        val marker = ";base64,"
        val markerIndex = value.indexOf(marker)
        if (value.startsWith("data:") && markerIndex > 0) {
            val prefix = value.substring(0, markerIndex + marker.length)
            val payloadLength = value.length - prefix.length
            return "$prefix<base64 已省略：$payloadLength 字符>"
        }
        if (value.length > 4096) {
            return value.take(200) + "…<已省略：${value.length} 字符>"
        }
        return value
    }
}

object TaskStore {
    private const val MAX_TASKS = 20
    private val tasks = LinkedHashMap<String, JSONObject>()

    @Synchronized
    fun put(task: JSONObject): String? {
        val taskId = task.optString("task_id")
        if (taskId.isEmpty()) return null
        putKeyed(taskId, task)
        return taskId
    }

    @Synchronized
    fun putKeyed(key: String, task: JSONObject) {
        if (key.isEmpty()) return
        tasks.remove(key)
        tasks[key] = task
        while (tasks.size > MAX_TASKS) {
            val oldest = tasks.keys.firstOrNull() ?: break
            tasks.remove(oldest)
        }
    }

    @Synchronized
    fun get(taskId: String?): JSONObject? {
        if (taskId.isNullOrEmpty()) return null
        return tasks[taskId]
    }

    @Synchronized
    fun remove(taskId: String?) {
        if (taskId.isNullOrEmpty()) return
        tasks.remove(taskId)
    }

    @Synchronized
    fun clear() {
        tasks.clear()
    }
}

object ResultStore {
    private const val MAX_RESULTS = 8
    private val results = LinkedHashMap<String, String>()

    @Synchronized
    fun put(taskId: String, content: String) {
        if (taskId.isEmpty()) return
        results.remove(taskId)
        results[taskId] = content
        while (results.size > MAX_RESULTS) {
            val oldest = results.keys.firstOrNull() ?: break
            results.remove(oldest)
        }
    }

    @Synchronized
    fun get(taskId: String?): String? {
        if (taskId.isNullOrEmpty()) return null
        return results[taskId]
    }

    @Synchronized
    fun remove(taskId: String?) {
        if (taskId.isNullOrEmpty()) return
        results.remove(taskId)
    }

    @Synchronized
    fun clear() {
        results.clear()
    }
}

object HistoryStore {
    private const val MAX_DETAILS = 10
    private val summaries = LinkedHashMap<String, JSONObject>()
    private val details = LinkedHashMap<String, JSONObject>()

    @Synchronized
    fun replaceSummaries(items: List<JSONObject>) {
        summaries.clear()
        for (item in items) {
            val id = item.optString("id")
            if (id.isNotEmpty()) summaries[id] = item
        }
    }

    @Synchronized
    fun getSummary(id: String?): JSONObject? {
        if (id.isNullOrEmpty()) return null
        return summaries[id]
    }

    @Synchronized
    fun putDetail(id: String, entry: JSONObject) {
        if (id.isEmpty()) return
        details.remove(id)
        details[id] = entry
        while (details.size > MAX_DETAILS) {
            val oldest = details.keys.firstOrNull() ?: break
            details.remove(oldest)
        }
    }

    @Synchronized
    fun getDetail(id: String?): JSONObject? {
        if (id.isNullOrEmpty()) return null
        return details[id]
    }

    @Synchronized
    fun remove(id: String?) {
        if (id.isNullOrEmpty()) return
        summaries.remove(id)
        details.remove(id)
    }

    @Synchronized
    fun clear() {
        summaries.clear()
        details.clear()
    }
}
