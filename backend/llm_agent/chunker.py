import re

_PROTECT_URL_RE = re.compile(r"https?://\S+|\b[\w.+-]+@[\w-]+\.[\w.-]+\b|\b\w+\.\w+(?:\.\w+)+\b|\d+\.\d+")
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+)$", re.MULTILINE)


class Chunky:
    def __init__(self):
        print("[Success] Loaded Chunky")

    def _split_sentences_safe(self, text: str) -> list[str]:
        """Split text into sentences without breaking URLs, emails, domains, or decimals."""
        placeholders: dict[str, str] = {}

        def _mask(match: re.Match) -> str:
            token = f"__PROTECTED_{len(placeholders)}__"
            placeholders[token] = match.group(0)
            return token

        masked = _PROTECT_URL_RE.sub(_mask, text.strip())
        raw_parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])", masked)
        sentences: list[str] = []
        for part in raw_parts:
            restored = part.strip()
            if not restored:
                continue
            for token, original in placeholders.items():
                restored = restored.replace(token, original)
            sentences.append(restored)
        return sentences

    def _split_by_headings(self, text: str) -> list[str]:
        """Split Markdown text into heading-scoped sections, ignoring '#' inside code fences."""
        heading_positions: list[int] = []
        in_fence = False
        offset = 0
        for line in text.splitlines(keepends=True):
            stripped = line.lstrip()
            if stripped.startswith("```") or stripped.startswith("~~~"):
                in_fence = not in_fence
            elif not in_fence and re.match(r"^#{1,3}\s+.+", line):
                heading_positions.append(offset)
            offset += len(line)

        if not heading_positions:
            return [text.strip()] if text.strip() else []

        sections: list[str] = []
        if heading_positions[0] > 0:
            preamble = text[: heading_positions[0]].strip()
            if preamble:
                sections.append(preamble)

        for idx, start in enumerate(heading_positions):
            end = heading_positions[idx + 1] if idx + 1 < len(heading_positions) else len(text)
            section = text[start:end].strip()
            if section:
                sections.append(section)
        return sections

    def chunk_maker(
        self, paragraph: str, overlap: int = 40, chunk_size: int = 250
    ) -> list[str]:
        """Markdown-heading-aware chunker with URL/email/decimal-safe sentence fallback."""
        if not paragraph or not paragraph.strip():
            return []

        all_chunks: list[str] = []
        for section in self._split_by_headings(paragraph):
            if len(section.split()) <= chunk_size:
                all_chunks.append(section)
                continue

            sentence_list = self._split_sentences_safe(section)
            current_chunk_sentences: list[str] = []
            current_word_count = 0

            for sentence in sentence_list:
                sentence_words = len(sentence.split())
                if (
                    current_word_count + sentence_words > chunk_size
                    and current_chunk_sentences
                ):
                    all_chunks.append(" ".join(current_chunk_sentences))
                    overlap_sentences: list[str] = []
                    overlap_words = 0
                    for prev_sentence in reversed(current_chunk_sentences):
                        prev_words = len(prev_sentence.split())
                        if overlap_words + prev_words <= overlap or not overlap_sentences:
                            overlap_sentences.insert(0, prev_sentence)
                            overlap_words += prev_words
                        else:
                            break
                    current_chunk_sentences = overlap_sentences
                    current_word_count = overlap_words

                current_chunk_sentences.append(sentence)
                current_word_count += sentence_words

            if current_chunk_sentences:
                all_chunks.append(" ".join(current_chunk_sentences))

        return all_chunks
