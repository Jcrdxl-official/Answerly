package com.answerly.app

import android.content.Context
import android.content.SharedPreferences

/**
 * Single entry point for the app's [SharedPreferences].
 *
 * The store used to be called `manual_relay`; [migrate] copies any legacy
 * values into the current `answerly` store once so upgrades keep settings.
 */
object Prefs {
    const val NAME = "answerly"
    private const val LEGACY_NAME = "manual_relay"
    private const val KEY_MIGRATED = "legacy_prefs_migrated"

    /** Default relay endpoint used when the user never configured one. */
    const val DEFAULT_URL = "ws://0.0.0.0/ws/device"

    /**
     * Returns the configured relay URL, or [DEFAULT_URL] when nothing was
     * saved. A trailing slash is trimmed so the server appends query params
     * without producing a doubled slash.
     */
    fun relayUrl(context: Context): String {
        val saved = get(context).getString("url", "").orEmpty().trim()
        if (saved.isEmpty()) return DEFAULT_URL
        return saved.trimEnd('/')
    }

    fun get(context: Context): SharedPreferences =
        context.getSharedPreferences(NAME, Context.MODE_PRIVATE)

    fun migrate(context: Context) {
        val current = get(context)
        if (current.getBoolean(KEY_MIGRATED, false)) return

        val legacy = context.getSharedPreferences(LEGACY_NAME, Context.MODE_PRIVATE)
        val editor = current.edit()
        legacy.all.forEach { (key, value) ->
            if (current.contains(key)) return@forEach
            when (value) {
                is String -> editor.putString(key, value)
                is Boolean -> editor.putBoolean(key, value)
                is Int -> editor.putInt(key, value)
                is Long -> editor.putLong(key, value)
                is Float -> editor.putFloat(key, value)
                is Set<*> -> editor.putStringSet(key, value.mapNotNull { it as? String }.toSet())
            }
        }
        editor.putBoolean(KEY_MIGRATED, true).apply()
    }
}