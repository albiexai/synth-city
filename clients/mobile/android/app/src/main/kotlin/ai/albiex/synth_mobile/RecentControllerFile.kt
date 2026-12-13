package ai.albiex.synth_mobile

import android.content.Context
import android.system.ErrnoException
import android.system.Os
import android.system.OsConstants
import io.flutter.plugin.common.BinaryMessenger
import io.flutter.plugin.common.MethodChannel
import io.flutter.plugin.common.StandardMethodCodec
import java.io.File
import java.io.IOException
import java.nio.ByteBuffer

private const val MAX_BYTES = 32 * 1024

internal fun bindRecentControllers(context: Context, messenger: BinaryMessenger) {
    MethodChannel(
        messenger,
        "synth_mobile/recent_controllers",
        StandardMethodCodec.INSTANCE,
        messenger.makeBackgroundTaskQueue(),
    ).setMethodCallHandler { call, result ->
        try {
            val directory = context.noBackupFilesDir ?: throw IOException()
            val file = File(directory, "recent-controllers.json")
            when (call.method) {
                "read" -> result.success(readHistory(file))
                "write" -> {
                    val json = call.arguments as? String ?: throw IOException()
                    writeHistory(file, json)
                    result.success(null)
                }
                else -> result.notImplemented()
            }
        } catch (_: IOException) {
            result.error("storage", null, null)
        } catch (_: SecurityException) {
            result.error("storage", null, null)
        }
    }
}

private fun readHistory(file: File): String? {
    // Only a missing file is an empty history. Do not mask an unreadable file
    // as absent and let the next update replace it.
    val size = try {
        Os.stat(file.path).st_size
    } catch (e: ErrnoException) {
        if (e.errno == OsConstants.ENOENT) return null
        throw IOException(e)
    }
    if (size > MAX_BYTES) throw IOException()
    return Charsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(file.readBytes())).toString()
}

private fun writeHistory(file: File, json: String) {
    if (json.length > MAX_BYTES) throw IOException()
    val bytes = json.toByteArray(Charsets.UTF_8)
    if (bytes.size > MAX_BYTES) throw IOException()
    // A same-directory rename atomically replaces the old snapshot. Do not
    // acknowledge the update until the new contents are synced and renamed.
    val pending = File(file.parentFile, "${file.name}.new")
    try {
        pending.outputStream().use { out ->
            out.write(bytes)
            out.fd.sync()
        }
        if (!pending.renameTo(file)) throw IOException()
    } finally {
        pending.delete()
    }
}
