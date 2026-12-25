package com.aiops.core

/** The Markdown agents write, cut into blocks and styled pieces. Small on purpose: what it does not know stays text. */
sealed interface Block {
    data class Heading(val level: Int, val spans: List<Span>) : Block
    data class Text(val spans: List<Span>) : Block
    data class Item(val depth: Int, val mark: String, val spans: List<Span>) : Block
    data class Quote(val spans: List<Span>) : Block
    data class Code(val text: String) : Block
    data class Table(val rows: List<List<List<Span>>>) : Block
    data object Rule : Block
}

data class Span(val text: String, val bold: Boolean = false, val code: Boolean = false, val link: String? = null)

object Markdown {
    private val HEADING = Regex("^(#{1,6})\\s+(.+?)\\s*#*$")
    private val ITEM = Regex("^(\\s*)([-*+]|\\d+[.)])\\s+(.*)$")
    private val RULE = Regex("^\\s*([-*_])(\\s*\\1){2,}\\s*$")
    private val CELLS = Regex("^\\s*\\|.*\\|\\s*$")
    private val DIVIDER = Regex("^[\\s|:-]+$")
    private val INLINE = Regex("`([^`]+)`|\\*\\*(.+?)\\*\\*|\\[([^\\]]+)]\\((https?://[^\\s)]+)\\)|(https?://[^\\s<>()，。；、）]+)")

    fun parse(source: String): List<Block> {
        val out = mutableListOf<Block>()
        val para = mutableListOf<String>()
        fun flush() { if (para.isNotEmpty()) { out += Block.Text(inline(para.joinToString("\n"))); para.clear() } }
        val lines = source.replace("\r\n", "\n").split("\n")
        var i = 0
        while (i < lines.size) {
            val line = lines[i]
            val fence = line.trimStart()
            if (fence.startsWith("```")) {
                flush()
                val code = mutableListOf<String>()
                i++
                while (i < lines.size && !lines[i].trimStart().startsWith("```")) code += lines[i++]   // not closed yet: still being written
                out += Block.Code(code.joinToString("\n"))
                i++
                continue
            }
            val heading = HEADING.matchEntire(line)
            val item = ITEM.matchEntire(line)
            when {
                line.isBlank() -> flush()
                heading != null -> { flush(); out += Block.Heading(heading.groupValues[1].length, inline(heading.groupValues[2])) }
                RULE.matches(line) -> { flush(); out += Block.Rule }
                CELLS.matches(line) -> {
                    flush()
                    val rows = mutableListOf<List<List<Span>>>()
                    while (i < lines.size && CELLS.matches(lines[i])) {
                        if (!DIVIDER.matches(lines[i])) rows += lines[i].trim().trim('|').split("|").map { inline(it.trim()) }
                        i++
                    }
                    if (rows.isNotEmpty()) out += Block.Table(rows)
                    continue
                }
                item != null -> {
                    flush()
                    val (indent, mark, text) = item.destructured
                    out += Block.Item(indent.replace("\t", "  ").length / 2, if (mark[0].isDigit()) mark else "•", inline(text))
                }
                line.startsWith(">") -> { flush(); out += Block.Quote(inline(line.trimStart('>').trim())) }
                else -> para += line
            }
            i++
        }
        flush()
        return out
    }

    fun inline(text: String): List<Span> {
        val out = mutableListOf<Span>()
        var at = 0
        for (m in INLINE.findAll(text)) {
            if (m.range.first > at) out += Span(text.substring(at, m.range.first))
            val (code, bold, label, href, bare) = m.destructured
            when {
                code.isNotEmpty() -> out += Span(code, code = true)
                bold.isNotEmpty() -> inline(bold).forEach { out += it.copy(bold = true) }
                href.isNotEmpty() -> out += Span(label, link = href)
                else -> out += Span(bare, link = bare)
            }
            at = m.range.last + 1
        }
        if (at < text.length) out += Span(text.substring(at))
        return out
    }
}
