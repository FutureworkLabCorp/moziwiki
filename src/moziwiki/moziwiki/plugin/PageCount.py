"""<<PageCount()>>: how many pages the wiki has."""


def macro(wiki, args):
    return len(wiki.pages)
