package com.answerly.app

import android.app.Service
import android.content.Intent
import android.graphics.Color
import android.graphics.PixelFormat
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.provider.Settings
import android.util.Log
import android.view.Gravity
import android.view.MotionEvent
import android.view.View
import android.view.ViewConfiguration
import android.view.WindowManager
import android.widget.LinearLayout
import android.widget.TextView
import kotlin.math.abs
import kotlin.math.roundToInt

internal class FloatingWindowController(private val service: Service) {
    private val windowManager =
        service.getSystemService(WindowManager::class.java)
            ?: error("WindowManager is unavailable")

    private var container: LinearLayout? = null
    private var statusView: TextView? = null
    private var statusDot: View? = null

    fun update(
        enabled: Boolean,
        appInForeground: Boolean,
        status: RelayState.Status,
        notice: String? = null
    ) {
        if (!enabled || appInForeground || !Settings.canDrawOverlays(service)) {
            remove()
            return
        }

        if (container == null) addWindow()
        val textView = statusView ?: return
        if (notice != null) {
            textView.text = notice
            textView.setTypeface(null, Typeface.BOLD)
            statusDot?.background = GradientDrawable().apply {
                shape = GradientDrawable.OVAL
                setColor(Color.rgb(255, 152, 0))
            }
        } else {
            textView.setText(
                when (status) {
                    RelayState.Status.CONNECTED -> R.string.floating_status_connected
                    RelayState.Status.CONNECTING -> R.string.floating_status_connecting
                    RelayState.Status.DISCONNECTED -> R.string.floating_status_disconnected
                }
            )
            textView.setTypeface(null, Typeface.NORMAL)
            val color = when (status) {
                RelayState.Status.CONNECTED -> Color.rgb(76, 175, 80)
                RelayState.Status.CONNECTING -> Color.rgb(255, 193, 7)
                RelayState.Status.DISCONNECTED -> Color.rgb(244, 67, 54)
            }
            statusDot?.background = GradientDrawable().apply {
                shape = GradientDrawable.OVAL
                setColor(color)
            }
        }
        container?.contentDescription = textView.text
    }

    fun remove() {
        val current = container ?: return
        try {
            windowManager.removeView(current)
        } catch (_: IllegalArgumentException) {
            Log.d(TAG, "Floating window was already removed")
        }
        container = null
        statusView = null
        statusDot = null
    }

    private fun addWindow() {
        val dotSize = dp(9)
        val dot = View(service).apply {
            background = GradientDrawable().apply {
                shape = GradientDrawable.OVAL
                setColor(Color.WHITE)
            }
        }
        val text = TextView(service).apply {
            setTextColor(Color.WHITE)
            textSize = 14f
            maxLines = 1
        }
        val root = LinearLayout(service).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(14), dp(10), dp(16), dp(10))
            background = GradientDrawable().apply {
                cornerRadius = dp(24).toFloat()
                setColor(Color.argb(238, 35, 39, 47))
            }
            elevation = dp(8).toFloat()
            addView(dot, LinearLayout.LayoutParams(dotSize, dotSize).apply {
                marginEnd = dp(9)
            })
            addView(text, LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            ))
        }
        val params = WindowManager.LayoutParams(
            WindowManager.LayoutParams.WRAP_CONTENT,
            WindowManager.LayoutParams.WRAP_CONTENT,
            WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL,
            PixelFormat.TRANSLUCENT
        ).apply {
            gravity = Gravity.TOP or Gravity.END
            x = dp(12)
            y = dp(144)
        }
        attachTouchHandler(root, params)
        try {
            windowManager.addView(root, params)
            container = root
            statusView = text
            statusDot = dot
        } catch (error: SecurityException) {
            Log.w(TAG, "Cannot show floating window without overlay permission", error)
        } catch (error: WindowManager.BadTokenException) {
            Log.w(TAG, "Android rejected the floating window", error)
        }
    }

    private fun attachTouchHandler(
        view: View,
        params: WindowManager.LayoutParams
    ) {
        val touchSlop = ViewConfiguration.get(service).scaledTouchSlop
        var downX = 0f
        var downY = 0f
        var initialX = 0
        var initialY = 0
        var dragged = false

        view.setOnTouchListener { _, event ->
            when (event.actionMasked) {
                MotionEvent.ACTION_DOWN -> {
                    downX = event.rawX
                    downY = event.rawY
                    initialX = params.x
                    initialY = params.y
                    dragged = false
                    true
                }
                MotionEvent.ACTION_MOVE -> {
                    val deltaX = event.rawX - downX
                    val deltaY = event.rawY - downY
                    if (abs(deltaX) > touchSlop || abs(deltaY) > touchSlop) {
                        dragged = true
                    }
                    if (dragged) {
                        val display = service.resources.displayMetrics
                        params.x = (initialX - deltaX).roundToInt().coerceIn(
                            0,
                            (display.widthPixels - view.width).coerceAtLeast(0)
                        )
                        params.y = (initialY + deltaY).roundToInt().coerceIn(
                            0,
                            (display.heightPixels - view.height).coerceAtLeast(0)
                        )
                        try {
                            windowManager.updateViewLayout(view, params)
                        } catch (_: IllegalArgumentException) {
                            remove()
                        }
                    }
                    true
                }
                MotionEvent.ACTION_UP -> {
                    if (!dragged) openApp()
                    true
                }
                MotionEvent.ACTION_CANCEL -> true
                else -> false
            }
        }
    }

    private fun openApp() {
        service.startActivity(
            Intent(service, MainActivity::class.java).apply {
                flags = Intent.FLAG_ACTIVITY_NEW_TASK or
                    Intent.FLAG_ACTIVITY_CLEAR_TOP or
                    Intent.FLAG_ACTIVITY_SINGLE_TOP
            }
        )
    }

    private fun dp(value: Int): Int =
        (value * service.resources.displayMetrics.density).roundToInt()

    private companion object {
        const val TAG = "AnswerlyFloatingWindow"
    }
}
