package com.aiops.centre

import android.content.Intent
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.viewModels
import androidx.compose.runtime.SideEffect
import androidx.lifecycle.viewmodel.initializer
import androidx.lifecycle.viewmodel.viewModelFactory
import com.aiops.centre.ui.AiopsTheme
import com.aiops.centre.ui.Root
import com.aiops.core.Target

class MainActivity : ComponentActivity() {
    private val model: Model by viewModels { viewModelFactory { initializer { Model(application) } } }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val dark = SystemBarStyle.dark(android.graphics.Color.TRANSPARENT)
        enableEdgeToEdge(dark, dark)
        if (savedInstanceState == null) handle(intent)
        setContent {
            AiopsTheme {
                val place = model.place
                SideEffect { (application as App).visible = place }
                Root(model)
            }
        }
    }

    override fun onNewIntent(intent: Intent) { super.onNewIntent(intent); handle(intent) }

    private fun handle(intent: Intent) {
        if (model.api == null) return
        if (intent.action == Intent.ACTION_SEND) {
            val text = listOfNotNull(intent.getStringExtra(Intent.EXTRA_SUBJECT), intent.getStringExtra(Intent.EXTRA_TEXT))
            if (text.isNotEmpty()) model.share(text.distinct().joinToString("\n"))
        } else Target.decode(intent.getStringExtra(Notifier.EXTRA))?.let(model::go)
    }

    override fun onStart() { super.onStart(); (application as App).inFront = true; model.resume() }
    override fun onStop() { (application as App).inFront = false; model.pause(); super.onStop() }
}
