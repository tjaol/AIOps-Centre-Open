package com.aiops.centre

import android.content.Context
import android.content.Intent
import androidx.core.content.FileProvider
import com.aiops.core.Api
import com.aiops.core.Release
import java.io.File

/** Updates come from the owner's own platform (/app/aiops.apk). Android checks that they carry the same signature. */
object Updater {
    suspend fun newer(api: Api): Release? = api.release()?.takeIf { it.code > BuildConfig.VERSION_CODE }

    suspend fun install(c: Context, api: Api, release: Release, progress: (Float) -> Unit) {
        val file = File(c.cacheDir, "update").apply { mkdirs() }.resolve("aiops-${release.code}.apk")
        api.downloadApk(release, file, progress)
        c.startActivity(Intent(Intent.ACTION_VIEW)
            .setDataAndType(FileProvider.getUriForFile(c, "${c.packageName}.files", file), "application/vnd.android.package-archive")
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK))
    }
}
