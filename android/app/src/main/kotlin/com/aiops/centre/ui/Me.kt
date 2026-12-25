package com.aiops.centre.ui

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.PowerManager
import android.provider.Settings
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.compose.LifecycleResumeEffect
import com.aiops.centre.BuildConfig
import com.aiops.centre.Model
import com.aiops.centre.Notifier
import com.aiops.centre.WatchService
import com.aiops.core.Login
import com.aiops.core.Release
import com.aiops.core.Server
import com.journeyapps.barcodescanner.ScanContract
import com.journeyapps.barcodescanner.ScanOptions

@Composable fun SignIn(m: Model, modifier: Modifier) {
    val c = LocalContext.current
    var url by rememberSaveable { mutableStateOf(m.lastUrl) }
    var token by remember { mutableStateOf("") }
    var typing by rememberSaveable { mutableStateOf(false) }
    val scan = rememberLauncherForActivityResult(ScanContract()) { r ->
        val text = r.contents ?: return@rememberLauncherForActivityResult
        val server = Login.fromQr(text, BuildConfig.DEBUG)
        if (server != null) m.signIn(server)
        else m.notice = "这个码里没有登录口令。在电脑上点「显示免输口令的登录码」再扫"
    }
    Column(modifier.fillMaxSize().imePadding().verticalScroll(rememberScrollState()).padding(20.dp), Arrangement.spacedBy(14.dp)) {
        Text("AI 指挥", fontSize = 28.sp, fontWeight = FontWeight.Bold, color = C.accent)
        Text("连接你电脑上的平台", fontSize = 17.sp)
        Panel {
            Text("1. 手机装好 Tailscale，用和电脑同一个账号登录并连接。", fontSize = 14.sp, lineHeight = 20.sp)
            Text("2. 在电脑的平台网页打开「手机访问」，点「显示免输口令的登录码」。", fontSize = 14.sp, lineHeight = 20.sp)
            Text("3. 点下面的按钮扫那个码。", fontSize = 14.sp, lineHeight = 20.sp)
        }
        Primary(if (m.busy) "正在连接" else "扫码登录", Modifier.fillMaxWidth(), !m.busy) {
            scan.launch(ScanOptions().setDesiredBarcodeFormats(ScanOptions.QR_CODE).setBeepEnabled(false).setOrientationLocked(false).setPrompt("对准电脑上的登录码"))
        }
        c.packageManager.getLaunchIntentForPackage("com.tailscale.ipn")?.let { i -> Plain("打开 Tailscale", Modifier.fillMaxWidth()) { c.startActivity(i) } }
        TextButton({ typing = !typing }) { Text("手动输入地址和口令") }
        if (typing) {
            OutlinedTextField(url, { url = it }, Modifier.fillMaxWidth(), label = { Text("地址") }, placeholder = { Text("https://电脑名.xxxx.ts.net") }, singleLine = true)
            OutlinedTextField(token, { token = it }, Modifier.fillMaxWidth(), label = { Text("口令") }, singleLine = true, visualTransformation = PasswordVisualTransformation())
            Primary("登录", enabled = !m.busy && url.isNotBlank() && token.isNotBlank()) {
                val at = Login.address(url, BuildConfig.DEBUG)
                if (at == null) m.notice = "地址不对，要以 https:// 开头" else m.signIn(Server(at, token.trim()))
            }
        }
    }
}

@SuppressLint("BatteryLife")   // installed from the owner's own platform, not from a store; there is no push service to use instead
@Composable fun MePage(m: Model, modifier: Modifier) {
    val c = LocalContext.current
    var look by remember { mutableIntStateOf(0) }   // back from a system page: read the permissions again
    LifecycleResumeEffect(Unit) { look++; onPauseOrDispose { } }
    val allowed = remember(look) { Notifier.allowed(c) }
    val free = remember(look) { c.getSystemService(PowerManager::class.java).isIgnoringBatteryOptimizations(c.packageName) }
    val connected by WatchService.state.collectAsState()
    var leaving by rememberSaveable { mutableStateOf(false) }
    val ask = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { ok -> look++; if (!ok) c.startActivity(notifySettings(c)) }
    Column(modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(horizontal = 12.dp), Arrangement.spacedBy(8.dp)) {
        Section("通知")
        Panel {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Column(Modifier.weight(1f)) {
                    Text("有事通知我")
                    Dim(if (!m.watching) "关着，只有打开应用才看得到" else if (connected) "已在后台连接" else "后台连接中，连不上会自动重试")
                }
                Switch(m.watching, { m.watch(it) })
            }
            if (m.watching && !allowed) Step("系统还没允许通知", "允许") {
                if (Build.VERSION.SDK_INT >= 33) ask.launch(Manifest.permission.POST_NOTIFICATIONS) else c.startActivity(notifySettings(c))
            }
            if (m.watching && !free) Step("手机睡着时可能收不到，把它设为不受电池限制", "设置") {
                c.startActivity(Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:${c.packageName}")))
            }
            if (m.watching) Dim("小米、华为、OPPO、vivo 等手机还要在系统设置里允许「自启动」。免打扰时段跟随平台设置。")
        }
        Section("应用")
        m.update?.let { UpdateCard(m, it) }
        Panel {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text("版本 ${BuildConfig.VERSION_NAME}", Modifier.weight(1f))
                if (m.update == null) TextButton({ m.checkUpdate() }, enabled = !m.busy) { Text("检查更新") }
            }
        }
        Section("连接")
        Panel {
            Dim(m.api?.server?.url.orEmpty())
            if (!m.canAct) Text("这是只读账号，只能看", fontSize = 14.sp, color = C.warn)
            Plain("退出登录", color = C.crit) { leaving = true }
        }
    }
    if (leaving) Confirm("退出登录？", "之后要重新扫码才能进来。", "退出", { leaving = false }) { leaving = false; m.signOut() }
}

private fun notifySettings(c: Context) = Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).putExtra(Settings.EXTRA_APP_PACKAGE, c.packageName)

@Composable private fun Step(text: String, button: String, onClick: () -> Unit) = Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
    Text(text, Modifier.weight(1f), color = C.warn, fontSize = 14.sp); Primary(button, onClick = onClick)
}

@Composable fun UpdateCard(m: Model, r: Release) = Panel(edge = C.accent.copy(alpha = .5f)) {
    Text("有新版本 ${r.name}", fontWeight = FontWeight.SemiBold)
    if (r.notes.isNotBlank()) Dim(r.notes)
    val p = m.downloading
    if (p != null) LinearProgressIndicator({ p }, Modifier.fillMaxWidth()) else Primary("下载并安装", enabled = !m.busy) { m.installUpdate() }
}
