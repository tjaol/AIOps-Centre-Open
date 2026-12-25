package com.aiops.centre.ui

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Button
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp

/** The colours of the web page (--cc-* in frontend/src/command.css). */
object C {
    val bg = Color(0xFF060A13)
    val card = Color(0xFF0E1624)
    val raised = Color(0xFF162236)
    val line = Color(0xFF22314A)
    val accent = Color(0xFF3EE0FF)
    val accent2 = Color(0xFF7C8CFF)
    val good = Color(0xFF53C556)
    val warn = Color(0xFFFBB315)
    val crit = Color(0xFFFF6B6B)
    val text = Color(0xFFE6EDF7)
    val dim = Color(0xFF93A4BD)
}

@Composable fun AiopsTheme(content: @Composable () -> Unit) = MaterialTheme(
    colorScheme = darkColorScheme(
        primary = C.accent, onPrimary = C.bg, secondary = C.accent2, onSecondary = C.bg, background = C.bg, onBackground = C.text,
        surface = C.bg, onSurface = C.text, surfaceVariant = C.raised, onSurfaceVariant = C.dim, outline = C.line, outlineVariant = C.line,
        error = C.crit, onError = C.bg, secondaryContainer = C.raised, onSecondaryContainer = C.accent, surfaceContainer = C.card,
        surfaceContainerHigh = C.raised, surfaceContainerHighest = C.raised, surfaceContainerLow = C.card,
    ), content = content)

fun stateColor(state: String): Color = when (state) {
    "completed" -> C.good
    "failed" -> C.crit
    "blocked", "awaiting_approval", "awaiting_tool_approval" -> C.warn
    "running", "reviewing", "rework", "queued" -> C.accent
    else -> C.dim
}

@Composable fun Panel(modifier: Modifier = Modifier, edge: Color = C.line, onClick: (() -> Unit)? = null, content: @Composable ColumnScope.() -> Unit) {
    val shape = RoundedCornerShape(12.dp)
    Surface(modifier.fillMaxWidth().clip(shape).then(if (onClick != null) Modifier.clickable(onClick = onClick) else Modifier),
        shape = shape, color = C.card, border = BorderStroke(1.dp, edge)) {
        Column(Modifier.padding(horizontal = 12.dp, vertical = 10.dp), verticalArrangement = Arrangement.spacedBy(6.dp), content = content)
    }
}

@Composable fun Section(text: String, modifier: Modifier = Modifier) =
    Text(text, modifier.padding(top = 6.dp), color = C.dim, fontSize = 13.sp, fontWeight = FontWeight.SemiBold)

@Composable fun Chip(text: String, color: Color = C.accent) = Text(text, Modifier.background(color.copy(alpha = .16f), RoundedCornerShape(6.dp))
    .padding(horizontal = 7.dp, vertical = 2.dp), color = color, fontSize = 12.sp, maxLines = 1)

@Composable fun Dim(text: String, modifier: Modifier = Modifier, maxLines: Int = Int.MAX_VALUE) =
    Text(text, modifier, color = C.dim, fontSize = 13.sp, lineHeight = 18.sp, maxLines = maxLines, overflow = androidx.compose.ui.text.style.TextOverflow.Ellipsis)

@Composable fun Mono(text: String, modifier: Modifier = Modifier) = Text(text, modifier.fillMaxWidth().background(C.bg, RoundedCornerShape(8.dp)).padding(8.dp),
    color = C.text, fontFamily = FontFamily.Monospace, fontSize = 13.sp, lineHeight = 18.sp)

private val pad = PaddingValues(horizontal = 16.dp, vertical = 8.dp)

@Composable fun Primary(text: String, modifier: Modifier = Modifier, enabled: Boolean = true, onClick: () -> Unit) =
    Button(onClick, modifier, enabled, contentPadding = pad) { Text(text, fontWeight = FontWeight.SemiBold) }

@Composable fun Plain(text: String, modifier: Modifier = Modifier, enabled: Boolean = true, color: Color = C.text, onClick: () -> Unit) =
    OutlinedButton(onClick, modifier, enabled, contentPadding = pad, colors = ButtonDefaults.outlinedButtonColors(contentColor = color)) { Text(text) }

/** A quiet text button, level with the text above it and no taller than needed. */
@Composable fun Quiet(text: String, enabled: Boolean = true, onClick: () -> Unit) =
    TextButton(onClick, Modifier.heightIn(min = 36.dp), enabled, contentPadding = PaddingValues(end = 16.dp)) { Text(text, fontSize = 14.sp) }
