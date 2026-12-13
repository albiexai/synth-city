package ai.albiex.synth_mobile

import android.app.KeyguardManager
import android.content.Context
import android.content.pm.ApplicationInfo
import android.os.Build
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.system.ErrnoException
import android.system.Os
import android.system.OsConstants
import io.flutter.plugin.common.BinaryMessenger
import io.flutter.plugin.common.MethodChannel
import io.flutter.plugin.common.StandardMethodCodec
import java.io.File
import java.io.IOException
import java.net.URI
import java.security.GeneralSecurityException
import java.security.KeyStore
import java.security.MessageDigest
import java.security.ProviderException
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

private const val KEY_ALIAS = "synth_mobile.sessions.v1"
private const val IV_BYTES = 12
private const val TAG_BYTES = 16
private const val MAX_TOKEN_BYTES = 8192
private val sessionLock = Any()

internal fun bindSessions(context: Context, messenger: BinaryMessenger) {
    MethodChannel(
        messenger,
        "synth_mobile/sessions",
        StandardMethodCodec.INSTANCE,
        messenger.makeBackgroundTaskQueue(),
    ).setMethodCallHandler { call, result ->
        if (call.method != "read" && call.method != "write" && call.method != "delete") {
            result.notImplemented()
            return@setMethodCallHandler
        }
        try {
            val args = call.arguments as? Map<*, *> ?: throw IllegalArgumentException()
            val origin = args["origin"] as? String ?: throw IllegalArgumentException()
            validateOrigin(context, origin)
            // Serialize key creation and file replacements even across Flutter engines.
            val value = synchronized(sessionLock) {
                val session = SessionFile(context, origin)
                when (call.method) {
                    "read" -> session.read()
                    "write" -> {
                        session.write(args["token"] as? String ?: throw IllegalArgumentException())
                        null
                    }
                    else -> {
                        session.delete()
                        null
                    }
                }
            }
            result.success(value)
        } catch (_: IllegalArgumentException) {
            result.error("invalid_arguments", null, null)
        } catch (_: IOException) {
            result.error("storage", null, null)
        } catch (_: ErrnoException) {
            result.error("storage", null, null)
        } catch (_: GeneralSecurityException) {
            result.error("storage", null, null)
        } catch (_: ProviderException) {
            result.error("storage", null, null)
        } catch (_: SecurityException) {
            result.error("storage", null, null)
        } catch (_: IllegalStateException) {
            result.error("storage", null, null)
        }
    }
}

private fun validateOrigin(context: Context, origin: String) {
    val uri = URI.create(origin)
    val host = uri.host ?: throw IllegalArgumentException()
    require(host == host.lowercase() && '%' !in host)
    val defaultPort = when (uri.scheme) {
        "https" -> 443
        "http" -> {
            require(host == "127.0.0.1")
            require(context.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE != 0)
            80
        }
        else -> throw IllegalArgumentException()
    }
    val port = if (uri.port == -1) "" else {
        require(uri.port in 1..65535 && uri.port != defaultPort)
        ":${uri.port}"
    }
    // Reject userinfo, paths (even a slash), queries, fragments and empty ports.
    require(origin == "${uri.scheme}://$host$port")
}

private fun validToken(token: String) =
    token.length in 1..MAX_TOKEN_BYTES && token.all { it in '!'..'~' }

private class SessionFile(private val context: Context, origin: String) {
    private val directory = context.noBackupFilesDir?.takeIf { it.isDirectory } ?: throw IOException()
    private val aad = origin.toByteArray(Charsets.UTF_8)
    private val digest = MessageDigest.getInstance("SHA-256").digest(aad).toHexString()
    private val file = File(directory, "session-$digest.bin")
    private val pending = File(directory, "${file.name}.new")

    private fun requireUnlocked() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.P ||
            context.getSystemService(KeyguardManager::class.java)?.isDeviceLocked != false
        ) throw GeneralSecurityException()
    }

    fun read(): String? {
        requireUnlocked()
        val size = sizeOrNull(file) ?: return null
        if (size - IV_BYTES - TAG_BYTES !in 1L..MAX_TOKEN_BYTES.toLong()) throw IOException()
        val bytes = file.readBytes()
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        val parameters = GCMParameterSpec(TAG_BYTES * 8, bytes, 0, IV_BYTES)
        cipher.init(Cipher.DECRYPT_MODE, sessionKey(create = false), parameters)
        cipher.updateAAD(aad)
        val token = cipher.doFinal(bytes, IV_BYTES, bytes.size - IV_BYTES).toString(Charsets.US_ASCII)
        if (!validToken(token)) throw IOException()
        return token
    }

    fun write(token: String) {
        require(validToken(token))
        requireUnlocked()
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, sessionKey(create = true))
        cipher.updateAAD(aad)
        val iv = cipher.iv
        if (iv.size != IV_BYTES) throw GeneralSecurityException()
        val encrypted = cipher.doFinal(token.toByteArray(Charsets.US_ASCII))
        // Only the provider-generated IV and ciphertext with its tag reach disk.
        try {
            pending.outputStream().use { out ->
                out.write(iv)
                out.write(encrypted)
                out.fd.sync()
            }
            Os.rename(pending.path, file.path)
            syncDirectory()
        } finally {
            pending.delete()
        }
    }

    fun delete() {
        val hasPending = sizeOrNull(pending) != null
        val hasSession = sizeOrNull(file) != null
        if (!hasPending && !hasSession) return
        requireUnlocked()
        // Deletion must still work if the key is lost or the record is corrupt.
        if (hasPending) Os.remove(pending.path)
        if (hasSession) Os.remove(file.path)
        syncDirectory()
    }

    private fun sizeOrNull(target: File): Long? = try {
        Os.stat(target.path).st_size
    } catch (e: ErrnoException) {
        if (e.errno != OsConstants.ENOENT) throw e
        null
    }

    private fun syncDirectory() {
        val fd = Os.open(directory.path, OsConstants.O_RDONLY, 0)
        try {
            Os.fsync(fd)
        } finally {
            Os.close(fd)
        }
    }

    private fun sessionKey(create: Boolean): SecretKey {
        val store = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        val key = store.getKey(KEY_ALIAS, null)
        if (key is SecretKey) return key
        // Never replace an unavailable key beneath existing sessions.
        if (!create || key != null || store.containsAlias(KEY_ALIAS) ||
            directory.list { _, name -> name.startsWith("session-") && name.endsWith(".bin") }
                ?.isEmpty() != true || Build.VERSION.SDK_INT < Build.VERSION_CODES.P
        ) throw GeneralSecurityException()
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        generator.init(
            KeyGenParameterSpec.Builder(KEY_ALIAS, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setKeySize(256)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setUnlockedDeviceRequired(true)
                .build(),
        )
        return generator.generateKey()
    }
}
