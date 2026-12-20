package com.answerly.app

import android.content.Intent
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.graphics.Color
import android.net.Uri
import android.os.Bundle
import android.util.Base64
import android.view.View
import android.view.ViewGroup
import android.widget.EditText
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import com.google.android.material.appbar.MaterialToolbar
import com.google.android.material.button.MaterialButton
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.util.Locale
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import kotlin.math.roundToInt

class ChatActivity : AppCompatActivity() {
    companion object {
        const val EXTRA_TASK_ID = "task_id"
        const val EXTRA_TASK = "task"
        const val EXTRA_CONTENT = "content"
        const val EXTRA_READ_ONLY = "read_only"

        private const val MAX_UPLOAD_EDGE = 1600
        private const val MIN_COMPRESS_EDGE = 320
        private const val THUMBNAIL_EDGE = 256
        private const val JPEG_QUALITY = 82
        private const val MAX_INTENT_CONTENT_CHARS = 64_000
        private const val PER_IMAGE_BUDGET_BYTES =
            TaskContent.MAX_TOTAL_IMAGE_BYTES / TaskContent.MAX_IMAGES
    }

    private data class PreparedImage(
        val mimeType: String,
        val base64: String,
        val byteSize: Int,
        val thumbnail: Bitmap?
    )

    private lateinit var task: JSONObject
    private var taskId: String = ""
    private var readOnly = false
    private lateinit var answer: EditText
    private lateinit var chatContainer: LinearLayout
    private lateinit var chatScroll: ScrollView
    private lateinit var imagePreviewContainer: LinearLayout
    private lateinit var addImageButton: MaterialButton
    private lateinit var clearImagesButton: MaterialButton
    private lateinit var sendButton: MaterialButton
    private val selectedImages = mutableListOf<PreparedImage>()
    private var pendingCount = 0
    private var clearGeneration = 0
    private val compressor: ExecutorService = Executors.newSingleThreadExecutor { runnable ->
        Thread(runnable, "answerly-image-compress").apply { isDaemon = true }
    }
    private val imagePicker = registerForActivityResult(
        ActivityResultContracts.OpenMultipleDocuments()
    ) { uris -> addSelectedImages(uris) }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        Monet.apply(this)
        setContentView(R.layout.activity_chat)
        applyEdgeToEdge(findViewById(R.id.chatRoot))
        readOnly = intent.getBooleanExtra(EXTRA_READ_ONLY, false)
        val requestedId = intent.getStringExtra(EXTRA_TASK_ID)
        val loaded = TaskStore.get(requestedId)
            ?: parseLegacyTask(intent.getStringExtra(EXTRA_TASK))?.also { legacy ->
                val key = requestedId?.takeIf { it.isNotEmpty() }
                    ?: legacy.optString("task_id").ifEmpty { legacy.optString("id") }
                if (key.isNotEmpty()) TaskStore.putKeyed(key, legacy)
            }
        if (loaded == null) {
            Toast.makeText(this, R.string.task_missing, Toast.LENGTH_SHORT).show()
            finish()
            return
        }
        task = loaded
        taskId = loaded.optString("task_id").ifEmpty {
            requestedId?.takeIf { it.isNotEmpty() } ?: loaded.optString("id")
        }
        answer = findViewById(R.id.answerInput)
        chatContainer = findViewById(R.id.chatContainer)
        chatScroll = findViewById(R.id.chatScroll)
        imagePreviewContainer = findViewById(R.id.imagePreviewContainer)
        addImageButton = findViewById(R.id.addImageButton)
        clearImagesButton = findViewById(R.id.clearImagesButton)
        sendButton = findViewById(R.id.sendButton)

        findViewById<MaterialToolbar>(R.id.chatToolbar).setNavigationOnClickListener {
            finish()
        }
        findViewById<MaterialButton>(R.id.rawButton).setOnClickListener { showRawTask() }
        addImageButton.setOnClickListener {
            val remaining = TaskContent.MAX_IMAGES - selectedImages.size - pendingCount
            if (remaining <= 0) {
                Toast.makeText(
                    this,
                    getString(R.string.image_too_many, TaskContent.MAX_IMAGES),
                    Toast.LENGTH_SHORT
                ).show()
                return@setOnClickListener
            }
            imagePicker.launch(arrayOf("image/jpeg", "image/png", "image/webp"))
        }
        clearImagesButton.setOnClickListener { clearImages() }
        sendButton.setOnClickListener { submitAnswer() }

        if (readOnly) {
            findViewById<ViewGroup>(R.id.answerSection).visibility = ViewGroup.GONE
        }
        updateInputControls()
        renderChat()
    }

    private fun parseLegacyTask(raw: String?): JSONObject? {
        if (raw.isNullOrEmpty()) return null
        return try {
            JSONObject(raw)
        } catch (_: Exception) {
            null
        }
    }

    private fun renderChat() {
        chatContainer.removeAllViews()
        val messages = task.optJSONArray("messages")
        if (messages != null) {
            ChatBubbles.renderMessages(this, chatContainer, messages)
        }
        val response = task.opt("response")
        if (response != null && response != JSONObject.NULL) {
            ChatBubbles.addResponse(this, chatContainer, response)
        }
        chatScroll.post { chatScroll.fullScroll(ScrollView.FOCUS_DOWN) }
    }

    private fun showRawTask() {
        val raw = TextView(this).apply {
            text = TaskContent.sanitizeForDisplay(task)
            textSize = 13f
            setTextIsSelectable(true)
            setPadding(24, 16, 24, 16)
        }
        AlertDialog.Builder(this)
            .setTitle(R.string.raw)
            .setView(ScrollView(this).apply { addView(raw) })
            .setPositiveButton(R.string.ok, null)
            .show()
    }

    private fun submitAnswer() {
        if (readOnly || pendingCount > 0) return
        val text = answer.text.toString().trim()
        if (text.isEmpty() && selectedImages.isEmpty()) return
        if (taskId.isEmpty()) {
            Toast.makeText(this, R.string.task_missing, Toast.LENGTH_SHORT).show()
            finish()
            return
        }
        val content = if (selectedImages.isEmpty()) {
            text
        } else {
            JSONArray().apply {
                if (text.isNotEmpty()) put(JSONObject().put("type", "text").put("text", text))
                selectedImages.forEach { image ->
                    put(
                        JSONObject()
                            .put("type", "image")
                            .put("mime_type", image.mimeType)
                            .put("data", image.base64)
                    )
                }
            }.toString()
        }
        ResultStore.put(taskId, content)
        val result = Intent().putExtra(EXTRA_TASK_ID, taskId)
        if (content.length <= MAX_INTENT_CONTENT_CHARS) {
            result.putExtra(EXTRA_CONTENT, content)
        }
        setResult(RESULT_OK, result)
        finish()
    }

    private fun addSelectedImages(uris: List<Uri>) {
        if (readOnly || uris.isEmpty()) return
        val available = TaskContent.MAX_IMAGES - selectedImages.size - pendingCount
        if (available <= 0) {
            Toast.makeText(
                this,
                getString(R.string.image_too_many, TaskContent.MAX_IMAGES),
                Toast.LENGTH_SHORT
            ).show()
            return
        }
        val accepted = if (uris.size > available) {
            Toast.makeText(
                this,
                getString(R.string.image_too_many, TaskContent.MAX_IMAGES),
                Toast.LENGTH_SHORT
            ).show()
            uris.take(available)
        } else {
            uris
        }
        val generation = clearGeneration
        pendingCount += accepted.size
        Toast.makeText(this, R.string.image_processing, Toast.LENGTH_SHORT).show()
        updateInputControls()
        for (uri in accepted) {
            compressor.execute {
                val prepared = prepareImage(uri)
                runOnUiThread {
                    if (isFinishing || isDestroyed) {
                        prepared?.thumbnail?.recycle()
                        return@runOnUiThread
                    }
                    pendingCount = (pendingCount - 1).coerceAtLeast(0)
                    if (generation != clearGeneration) {
                        prepared?.thumbnail?.recycle()
                        updateInputControls()
                        return@runOnUiThread
                    }
                    if (prepared == null) {
                        Toast.makeText(this, R.string.image_add_failed, Toast.LENGTH_SHORT).show()
                    } else if (selectedImages.size >= TaskContent.MAX_IMAGES) {
                        prepared.thumbnail?.recycle()
                        Toast.makeText(
                            this,
                            getString(R.string.image_too_many, TaskContent.MAX_IMAGES),
                            Toast.LENGTH_SHORT
                        ).show()
                    } else {
                        val totalBytes = selectedImages.sumOf { it.byteSize } + prepared.byteSize
                        if (totalBytes > TaskContent.MAX_TOTAL_IMAGE_BYTES) {
                            prepared.thumbnail?.recycle()
                            Toast.makeText(this, R.string.image_total_too_large, Toast.LENGTH_SHORT).show()
                        } else {
                            selectedImages.add(prepared)
                            renderImagePreviews()
                        }
                    }
                    updateInputControls()
                }
            }
        }
    }

    private fun prepareImage(uri: Uri): PreparedImage? {
        return try {
            val decoded = decodeSampledFromUri(uri, MAX_UPLOAD_EDGE) ?: return null
            val flattened = flattenAlpha(decoded)
            val thumbnail = createThumbnail(flattened, THUMBNAIL_EDGE)
            val bytes = compressToBudget(flattened)
            if (bytes == null) {
                thumbnail?.recycle()
                return null
            }
            PreparedImage(
                mimeType = "image/jpeg",
                base64 = Base64.encodeToString(bytes, Base64.NO_WRAP),
                byteSize = bytes.size,
                thumbnail = thumbnail
            )
        } catch (_: OutOfMemoryError) {
            null
        } catch (_: Exception) {
            null
        }
    }

    private fun decodeSampledFromUri(uri: Uri, maxEdge: Int): Bitmap? {
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        val boundsStream = contentResolver.openInputStream(uri) ?: return null
        boundsStream.use { input ->
            BitmapFactory.decodeStream(input, null, bounds)
        }
        if (bounds.outWidth <= 0 || bounds.outHeight <= 0) return null
        val options = BitmapFactory.Options().apply {
            inSampleSize = ChatBubbles.sampleSize(bounds.outWidth, bounds.outHeight, maxEdge)
            inPreferredConfig = Bitmap.Config.ARGB_8888
        }
        val decodeStream = contentResolver.openInputStream(uri) ?: return null
        val decoded = decodeStream.use { input ->
            BitmapFactory.decodeStream(input, null, options)
        } ?: return null
        val longest = maxOf(decoded.width, decoded.height)
        if (longest <= maxEdge) return decoded
        val ratio = maxEdge.toFloat() / longest
        val width = (decoded.width * ratio).roundToInt().coerceAtLeast(1)
        val height = (decoded.height * ratio).roundToInt().coerceAtLeast(1)
        val scaled = Bitmap.createScaledBitmap(decoded, width, height, true)
        if (scaled !== decoded) decoded.recycle()
        return scaled
    }

    private fun flattenAlpha(source: Bitmap): Bitmap {
        if (!source.hasAlpha()) return source
        val rgb = Bitmap.createBitmap(source.width, source.height, Bitmap.Config.ARGB_8888)
        val canvas = Canvas(rgb)
        canvas.drawColor(Color.WHITE)
        canvas.drawBitmap(source, 0f, 0f, null)
        source.recycle()
        return rgb
    }

    private fun compressToBudget(source: Bitmap): ByteArray? {
        var current = source
        val qualities = intArrayOf(JPEG_QUALITY, 72, 62, 50, 40, 30)
        try {
            while (true) {
                for (quality in qualities) {
                    val out = ByteArrayOutputStream()
                    if (!current.compress(Bitmap.CompressFormat.JPEG, quality, out)) continue
                    if (out.size() <= PER_IMAGE_BUDGET_BYTES) return out.toByteArray()
                }
                val longest = maxOf(current.width, current.height)
                if (longest <= MIN_COMPRESS_EDGE) return null
                val width = (current.width * 0.75f).roundToInt().coerceAtLeast(1)
                val height = (current.height * 0.75f).roundToInt().coerceAtLeast(1)
                val scaled = Bitmap.createScaledBitmap(current, width, height, true)
                if (scaled !== current) {
                    current.recycle()
                    current = scaled
                }
            }
        } finally {
            if (!current.isRecycled) current.recycle()
        }
    }

    private fun createThumbnail(source: Bitmap, maxEdge: Int): Bitmap {
        val longest = maxOf(source.width, source.height)
        if (longest <= maxEdge) return source.copy(Bitmap.Config.ARGB_8888, false)
        val ratio = maxEdge.toFloat() / longest
        val width = (source.width * ratio).roundToInt().coerceAtLeast(1)
        val height = (source.height * ratio).roundToInt().coerceAtLeast(1)
        return Bitmap.createScaledBitmap(source, width, height, true)
    }

    private fun renderImagePreviews() {
        imagePreviewContainer.removeAllViews()
        val size = ChatBubbles.dp(this, 88)
        selectedImages.forEach { image ->
            val thumb = image.thumbnail
            if (thumb == null || thumb.isRecycled) return@forEach
            val view = ImageView(this).apply {
                setImageBitmap(thumb)
                scaleType = ImageView.ScaleType.CENTER_CROP
                contentDescription = getString(R.string.image)
                layoutParams = LinearLayout.LayoutParams(size, size).apply {
                    setMargins(4, 4, 4, 4)
                }
            }
            imagePreviewContainer.addView(view)
        }
    }

    private fun clearImages() {
        clearGeneration++
        imagePreviewContainer.removeAllViews()
        selectedImages.forEach { it.thumbnail?.recycle() }
        selectedImages.clear()
        updateInputControls()
    }

    private fun updateInputControls() {
        val processing = pendingCount > 0
        addImageButton.isEnabled = !readOnly && !processing &&
            selectedImages.size < TaskContent.MAX_IMAGES
        clearImagesButton.isEnabled = !processing && selectedImages.isNotEmpty()
        sendButton.isEnabled = !processing
    }

    override fun onDestroy() {
        compressor.shutdownNow()
        imagePreviewContainer.removeAllViews()
        selectedImages.forEach { it.thumbnail?.recycle() }
        selectedImages.clear()
        super.onDestroy()
    }
}
