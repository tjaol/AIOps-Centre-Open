package com.aiops.centre.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.LinkAnnotation
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.TextLinkStyles
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.withLink
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.aiops.core.Block
import com.aiops.core.Markdown
import com.aiops.core.Span

private fun styled(spans: List<Span>): AnnotatedString = buildAnnotatedString {
    for (s in spans) {
        val style = SpanStyle(
            color = if (s.code) C.accent else if (s.bold) C.warn else androidx.compose.ui.graphics.Color.Unspecified,
            fontWeight = if (s.bold) FontWeight.SemiBold else null, fontFamily = if (s.code) FontFamily.Monospace else null)
        val link = s.link
        if (link != null) withLink(LinkAnnotation.Url(link, TextLinkStyles(SpanStyle(color = C.accent2)))) { append(s.text) }
        else withStyle(style) { append(s.text) }
    }
}

@Composable fun MarkdownText(source: String, modifier: Modifier = Modifier) {
    val blocks = remember(source) { Markdown.parse(source) }
    SelectionContainer(modifier) {
        Column(verticalArrangement = Arrangement.spacedBy(7.dp)) {
            for (b in blocks) when (b) {
                is Block.Heading -> Text(styled(b.spans), color = C.accent, fontWeight = FontWeight.Bold, fontSize = if (b.level <= 2) 17.sp else 15.sp)
                is Block.Text -> Body(b.spans)
                is Block.Item -> Row(Modifier.padding(start = (b.depth * 14).dp)) {
                    Text(b.mark, Modifier.width(if (b.mark.length > 2) 28.dp else 18.dp), color = C.accent, fontSize = 15.sp, lineHeight = 22.sp)
                    Body(b.spans)
                }
                is Block.Quote -> Row(Modifier.background(C.raised, RoundedCornerShape(6.dp)).padding(8.dp)) { Body(b.spans) }
                is Block.Code -> Text(b.text, Modifier.fillMaxWidth().background(C.bg, RoundedCornerShape(8.dp)).horizontalScroll(rememberScrollState()).padding(10.dp),
                    fontFamily = FontFamily.Monospace, fontSize = 13.sp, lineHeight = 18.sp)
                is Block.Table -> Column(Modifier.horizontalScroll(rememberScrollState()).border(1.dp, C.line, RoundedCornerShape(8.dp))) {
                    b.rows.forEachIndexed { i, row ->
                        Row(Modifier.background(if (i == 0) C.raised else C.card)) {
                            for (cell in row) Text(styled(cell), Modifier.width(130.dp).padding(8.dp), fontSize = 13.sp, lineHeight = 18.sp,
                                fontWeight = if (i == 0) FontWeight.SemiBold else null)
                        }
                    }
                }
                Block.Rule -> HorizontalDivider(color = C.line)
            }
        }
    }
}

@Composable private fun Body(spans: List<Span>) = Text(styled(spans), fontSize = 15.sp, lineHeight = 22.sp)
