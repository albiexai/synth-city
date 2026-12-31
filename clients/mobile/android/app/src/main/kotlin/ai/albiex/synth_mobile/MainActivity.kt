package ai.albiex.synth_mobile

import android.content.ActivityNotFoundException
import android.content.ClipData
import android.content.ClipDescription
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.PersistableBundle
import android.view.WindowManager
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel

class MainActivity : FlutterActivity() {
    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)
        bindRecentControllers(applicationContext, flutterEngine.dartExecutor.binaryMessenger)
        bindSessions(applicationContext, flutterEngine.dartExecutor.binaryMessenger)
        bindFactoryPairing(this, flutterEngine.dartExecutor.binaryMessenger)
        MethodChannel(flutterEngine.dartExecutor.binaryMessenger, "synth_mobile/privacy")
            .setMethodCallHandler { call, result ->
                if (call.method != "protectTerminal") {
                    result.notImplemented()
                } else {
                    val flag = WindowManager.LayoutParams.FLAG_SECURE
                    // Clearing this on route pop could expose a previously submitted
                    // Flutter surface before Android presents its replacement.
                    window.addFlags(flag)
                    result.success((window.attributes.flags and flag) != 0)
                }
            }
        MethodChannel(flutterEngine.dartExecutor.binaryMessenger, "synth_mobile/terminal_display")
            .setMethodCallHandler { call, result ->
                if (call.method != "setFullscreen" || call.arguments !is Boolean) {
                    result.notImplemented()
                    return@setMethodCallHandler
                }
                val bars = WindowCompat.getInsetsController(window, window.decorView)
                if (call.arguments == true) {
                    bars.systemBarsBehavior =
                        WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
                    bars.hide(WindowInsetsCompat.Type.systemBars())
                } else {
                    bars.systemBarsBehavior = WindowInsetsControllerCompat.BEHAVIOR_DEFAULT
                    bars.show(WindowInsetsCompat.Type.systemBars())
                }
                result.success(null)
            }
        MethodChannel(flutterEngine.dartExecutor.binaryMessenger, "synth_mobile/github")
            .setMethodCallHandler { call, result ->
                when (call.method) {
                    "openExternal" -> result.success(openExternal(call.arguments))
                    "copyCode" -> result.success(copySignInCode(this, call.arguments))
                    else -> result.notImplemented()
                }
            }
    }

    private fun openExternal(argument: Any?): Boolean {
        val url = argument as? String ?: return false
        val uri = Uri.parse(url)
        // Match the entire encoded authority: no user info, escapes or port,
        // including an empty port that Android would otherwise report as -1.
        if (uri.scheme != "https" || uri.encodedAuthority != "github.com") return false

        val intent = Intent(Intent.ACTION_VIEW, uri).addCategory(Intent.CATEGORY_BROWSABLE)
        return try {
            startActivity(intent)
            true
        } catch (_: ActivityNotFoundException) {
            false
        } catch (_: SecurityException) {
            false
        }
    }
}

// For the short code that a person types on GitHub, and nothing else.
internal fun copySignInCode(context: Context, argument: Any?): Boolean {
    val code = argument as? String ?: return false
    val clipboard = context.getSystemService(ClipboardManager::class.java) ?: return false
    val clip = ClipData.newPlainText("GitHub sign-in code", code)
    // Android 13 and later do not show a sensitive clip in the preview.
    clip.description.extras = PersistableBundle().apply {
        putBoolean(ClipDescription.EXTRA_IS_SENSITIVE, true)
    }
    clipboard.setPrimaryClip(clip)
    return true
}
