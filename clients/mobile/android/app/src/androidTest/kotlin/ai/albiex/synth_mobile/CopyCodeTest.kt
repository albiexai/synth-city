package ai.albiex.synth_mobile

import android.content.ClipboardManager
import android.content.Intent
import android.os.SystemClock
import androidx.test.platform.app.InstrumentationRegistry
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class CopyCodeTest {
    @Test
    fun theCodeIsCopiedAsASensitiveClip() {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        val activity = instrumentation.startActivitySync(
            Intent(instrumentation.targetContext, MainActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
        )
        try {
            // Android 10 and later give the clipboard only to the app in front.
            val deadline = SystemClock.uptimeMillis() + 10_000
            while (!activity.hasWindowFocus() && SystemClock.uptimeMillis() < deadline) {
                SystemClock.sleep(100)
            }
            assertTrue("The app has no window focus", activity.hasWindowFocus())

            instrumentation.runOnMainSync {
                assertTrue(copySignInCode(activity, "TEST-1234"))
            }

            val clip = activity.getSystemService(ClipboardManager::class.java).primaryClip!!
            assertEquals("TEST-1234", clip.getItemAt(0).text.toString())
            // Android 13 and later read this key to hide the preview. The literal
            // is the value of ClipDescription.EXTRA_IS_SENSITIVE.
            val sensitive = clip.description.extras
                ?.getBoolean("android.content.extra.IS_SENSITIVE")
            assertEquals(true, sensitive)
        } finally {
            activity.finish()
        }
    }
}
