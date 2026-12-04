package ai.albiex.synth_mobile

import android.content.ActivityNotFoundException
import android.content.Intent
import android.net.Uri
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel

class MainActivity : FlutterActivity() {
    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)
        MethodChannel(flutterEngine.dartExecutor.binaryMessenger, "synth_mobile/github")
            .setMethodCallHandler { call, result ->
                if (call.method != "openExternal") {
                    result.notImplemented()
                    return@setMethodCallHandler
                }
                result.success(openExternal(call.arguments))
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
