package ai.albiex.synth_mobile

import android.app.Activity
import android.icu.text.IDNA
import com.google.android.gms.common.moduleinstall.ModuleInstall
import com.google.android.gms.common.moduleinstall.ModuleInstallRequest
import com.google.mlkit.vision.barcode.common.Barcode
import com.google.mlkit.vision.codescanner.GmsBarcodeScannerOptions
import com.google.mlkit.vision.codescanner.GmsBarcodeScanning
import io.flutter.plugin.common.BinaryMessenger
import io.flutter.plugin.common.MethodChannel

internal fun bindFactoryPairing(activity: Activity, messenger: BinaryMessenger) {
    val channel = MethodChannel(messenger, "synth_mobile/pairing")
    val scanner by lazy {
        val options = GmsBarcodeScannerOptions.Builder()
            .setBarcodeFormats(Barcode.FORMAT_QR_CODE)
            .build()
        GmsBarcodeScanning.getClient(activity, options)
    }
    channel.setMethodCallHandler { call, result ->
        fun unavailable() = result.error("unavailable", null, null)
        when (call.method) {
            "asciiHost" -> {
                val host = call.arguments as? String
                if (host == null || host.length > 1024) {
                    result.success(null)
                    return@setMethodCallHandler
                }
                val idna = IDNA.getUTS46Instance(
                    IDNA.USE_STD3_RULES or IDNA.CHECK_BIDI or IDNA.CHECK_CONTEXTJ or IDNA.NONTRANSITIONAL_TO_ASCII,
                )
                val info = IDNA.Info()
                val ascii = idna.nameToASCII(host, StringBuilder(), info)
                result.success(if (info.hasErrors()) null else ascii.toString())
            }
            "prepare" -> {
                // A download must never launch a scanner over a typed address.
                val modules = ModuleInstall.getClient(activity)
                modules.areModulesAvailable(scanner).addOnCompleteListener { check ->
                    if (!check.isSuccessful) {
                        unavailable()
                    } else if (check.result.areModulesAvailable()) {
                        result.success(true)
                    } else {
                        val request = ModuleInstallRequest.newBuilder().addApi(scanner).build()
                        modules.installModules(request).addOnCompleteListener { install ->
                            if (install.isSuccessful) result.success(false) else unavailable()
                        }
                    }
                }
            }
            "scan" -> scanner.startScan().addOnCompleteListener { scan ->
                when {
                    scan.isCanceled -> result.success(null)
                    !scan.isSuccessful -> unavailable()
                    else -> result.success(scan.result.rawValue ?: "")
                }
            }
            else -> result.notImplemented()
        }
    }
}
