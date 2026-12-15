"""テキストの統計。"""


def char_count(text, include_spaces=True):
    """文字数を返す。include_spaces=False なら空白を数えない。"""
    if include_spaces:
        return len(text)
    return len([c for c in text if not c.isspace()])


def word_count(text):
    """単語数を返す。"""
    return len(text.split(" "))
