"""The smart rules of gemweb's tab mode, as plain code: standard library only, no network, no
browser, no import of gemweb or tabmode. gemweb.py loads this file from its own folder.

    plan_messages(items, tabs, ...)   which prompts share a message, and in which order they go out
    split_by_bytes(groups, sizes, max_bytes)   split only messages over the upload byte limit
    Health(tabs)                      fewer tabs, a pause or a stop after replies without a picture
    classify_reply(text)              "limit" | "policy" | "error" | "text" (the page driver has a twin)
    note_robot_check / robot_pause_left   the machine-wide 15 minute pause after a Google robot check
    record_message / speed_table / suggest_size   measured seconds per image for each message size

Nothing here reads a picture or any other file of the user: a picture is only a name. The two
state files (robot_pause.json, speed_stats.json) live in the folder the caller passes as state_dir.
"""
import json
import math
import os
import re
import threading
import time

MAX_PROMPTS = 10    # prompts in one message
MAX_PICTURES = 10   # DIFFERENT pictures in one message (the website's hard upload limit)
ROBOT_PAUSE_S = 900  # seconds every gemweb run waits after a Google robot check

SEARCH_NODES = 300000  # work limit of the exact searches in _pack_min and _as_even (per group of prompts)
CUT_WORK = 40000      # work limit of the search for an even cut with few uploads (per group)
FIND_WORK = 2000000   # work limit of the longer search for any even cut, run when that one found none
FULL_UP_TO = 24       # prompts in a group up to which SEARCH_NODES and FIND_WORK count in full (see _limit)
TIDY_STEPS = 200000   # work limit of the swap pass that lowers the uploads (per group of prompts)
STATS_KEEP = 200      # measured messages kept in speed_stats.json
MIN_SAMPLES = 3       # measured messages a size needs before suggest_size trusts it

__all__ = [
    "MAX_PROMPTS", "MAX_PICTURES", "ROBOT_PAUSE_S", "plan_messages", "ref_key", "count_pictures",
    "over_limit", "split_by_bytes", "Health", "classify_reply", "LIMIT_PHRASES", "POLICY_PHRASES", "ERROR_PHRASES",
    "note_robot_check", "robot_pause_left", "record_message", "speed_table", "suggest_size",
]


# ---------------------------------------------------------------------------------------------
# The planner
# ---------------------------------------------------------------------------------------------

def ref_key(ref):
    """One picture's identity: its path with the spelling evened out (slashes, "./", "x/..", and
    letter case where the system ignores it). The disk is never touched."""
    try:
        text = os.fspath(ref)
    except TypeError:
        text = str(ref)
    if isinstance(text, bytes):
        text = os.fsdecode(text)
    return os.path.normcase(os.path.normpath(text))


def _whole(value, default):
    """A count of at least 1 (a missing or odd value gives the default)."""
    if value is None or isinstance(value, bool):
        return default
    try:
        return max(1, int(value))
    except (TypeError, ValueError, OverflowError):
        return default


def _read_item(item):
    """(aspect or None, frozenset of picture keys, solo) of one item; missing keys are allowed.
    An odd value counts as missing: refs that are not a picture or a list, tuple or set of
    pictures are no pictures, and an aspect that is not text is no aspect."""
    d = item if isinstance(item, dict) else {}
    refs = d.get("refs")
    if isinstance(refs, (str, bytes, os.PathLike)):
        refs = (refs,)
    elif not isinstance(refs, (list, tuple, set, frozenset)):
        refs = ()
    keys = set()
    for r in refs:
        if r is None or isinstance(r, bool) or (isinstance(r, (str, bytes)) and not r):
            continue
        keys.add(ref_key(r))
    aspect = d.get("aspect")
    aspect = aspect.strip() if isinstance(aspect, str) else None
    return (aspect or None), frozenset(keys), bool(d.get("solo"))


def _item_list(items):
    """The items as a list (None is no items). Something that is not a row of items at all (a
    number, one dict, one text) is the caller's mistake and is said so in plain words."""
    if items is None:
        return []
    if isinstance(items, (dict, str, bytes)):
        raise ValueError(f"items must be a list of dicts, not one {type(items).__name__}")
    try:
        return list(items)
    except TypeError:
        raise ValueError(f"items must be a list of dicts, not {type(items).__name__}") from None


def count_pictures(items, indexes):
    """How many DIFFERENT pictures the items at `indexes` attach together."""
    items = _item_list(items)
    seen = set()
    for i in indexes:
        seen |= _read_item(items[i])[1]
    return len(seen)


def over_limit(items, max_pictures=MAX_PICTURES):
    """Indexes of the items whose own pictures alone are more than one message can hold. The
    planner sends each of them alone; the caller reports them."""
    cap = _whole(max_pictures, MAX_PICTURES)
    return [i for i, it in enumerate(_item_list(items)) if len(_read_item(it)[1]) > cap]


def split_by_bytes(groups, sizes, max_bytes):
    """Refine group_jobs' plan without changing its indexes or crossing message boundaries.

    sizes maps file names (or ref_key results) to bytes. Count each file once in a message.
    A missing file or a prompt too large by itself is left to the caller's file validation.
    """
    weights = {}
    for name, size in sizes.items():
        key = ref_key(name)
        weights[key] = max(weights.get(key, 0), size)
    out = []
    for group in groups:
        indexes = list(group["indexes"])
        if len(indexes) <= 1 or sum(weights.get(r, 0) for r in _read_item(group)[1]) <= max_bytes:
            out.append(indexes)
            continue
        if len(indexes) > MAX_PROMPTS or len(group["items"]) != len(indexes):
            raise ValueError("expected a planned message with at most 10 indexed prompts")
        refs = [_read_item(item)[1] for item in group["items"]]
        for mask in _byte_cut(refs, weights, max_bytes):
            out.append([idx for pos, idx in enumerate(indexes) if mask & (1 << pos)])
    return out


def _byte_cut(refs, weights, limit):
    """Best partition of at most ten prompts. A bit names a position in the original message."""
    count = 1 << len(refs)
    cost, uploads, best = [0] * count, [0] * count, [()] * count
    for mask in range(1, count):
        files = set().union(*(pics for i, pics in enumerate(refs) if mask & (1 << i)))
        cost[mask] = sum(weights.get(r, 0) for r in files)
        uploads[mask] = len(files)
        if cost[mask] <= limit or mask.bit_count() == 1:
            best[mask] = (mask,)
            continue
        # Try every feasible part containing the first prompt. Its complement has a smaller
        # mask, so its best partition is already known. A singleton is always kept separate
        # when its attachments alone exceed the limit.
        first = mask & -mask
        rest = mask ^ first
        best_score = None
        while True:
            part = first | rest
            if part == first or cost[part] <= limit:
                option = (part,) + best[mask ^ part]
                score = (len(option), sorted((p.bit_count() for p in option), reverse=True),
                         sum(cost[p] for p in option), sum(uploads[p] for p in option),
                         sorted((cost[p] for p in option), reverse=True), -part.bit_count(), part)
                if best_score is None or score < best_score:
                    best_score, best[mask] = score, option
            if not rest:
                break
            rest = (rest - 1) & (mask ^ first)
    return sorted(best[-1], key=lambda part: -part.bit_count())


def _even(idxs, count):
    """`count` runs of idxs in order, sizes differ by at most 1, larger first."""
    q, r = divmod(len(idxs), count)
    out, at = [], 0
    for k in range(count):
        size = q + (1 if k < r else 0)
        out.append(idxs[at:at + size])
        at += size
    return [m for m in out if m]


def _full(idxs, size):
    """Runs of idxs in order, each filled up to `size`."""
    return [idxs[k:k + size] for k in range(0, len(idxs), size)]


def _pick(left, pics, refs, max_pictures):
    """Position in `left` of the prompt to add to a message holding `pics`, or None when no prompt
    fits. A prompt that shares a picture with the message goes first (the one that adds the fewest
    new pictures), then the others in their own order."""
    best, best_pos = None, None
    for pos, i in enumerate(left):
        new = len(refs[i] - pics)
        if len(pics) + new > max_pictures:
            continue
        key = (0, new, pos) if new < len(refs[i]) else (1, 0, pos)
        if best is None or key < best:
            best, best_pos = key, pos
    return best_pos


def _fill(idxs, refs, max_prompts, max_pictures):
    """Messages filled as far as both limits allow, prompts that share pictures kept together."""
    left, out = list(idxs), []
    while left:
        msg = [left.pop(0)]
        pics = set(refs[msg[0]])
        while len(msg) < max_prompts:
            pos = _pick(left, pics, refs, max_pictures)
            if pos is None:
                break
            i = left.pop(pos)
            msg.append(i)
            pics |= refs[i]
        out.append(sorted(msg))
    return out


class _TooMuch(Exception):
    pass


def _limit(work, n, least):
    """The work limit for a group of n prompts: all of `work` up to FULL_UP_TO prompts. A larger
    group gets less, never under `least`: one step of a search costs more there, and a search
    that large ends only when its first tries fit, so the planning time stays about the same."""
    if n <= FULL_UP_TO:
        return work
    return max(least, work * FULL_UP_TO * FULL_UP_TO // (n * n))


def _search(idxs, refs, max_prompts, max_pictures, count, budget):
    """Exact: the prompts in at most `count` messages inside both limits, or None when that cannot
    be done. Raises _TooMuch when the work limit runs out first."""
    order = sorted(idxs, key=lambda i: (-len(refs[i]), i))
    bins = []

    def go(p):
        if budget[0] <= 0:
            raise _TooMuch()
        budget[0] -= 1
        if p == len(order):
            return True
        i = order[p]
        r = refs[i]
        for b in bins:
            if len(b[0]) >= max_prompts or len(b[1] | r) > max_pictures:
                continue
            old = b[1]
            b[0].append(i)
            b[1] = old | r
            if go(p + 1):
                return True
            b[0].pop()
            b[1] = old
        if len(bins) < count:
            bins.append([[i], set(r)])
            if go(p + 1):
                return True
            bins.pop()
        return False

    if not go(0):
        return None
    return sorted((sorted(b[0]) for b in bins), key=lambda m: m[0])


def _pack_min(idxs, refs, max_prompts, max_pictures):
    """As few messages as the two limits allow. The quick fill is right nearly always; when a
    simple count says fewer messages might do, an exact search (with a work limit) looks for them."""
    best = _fill(idxs, refs, max_prompts, max_pictures)
    n = len(idxs)
    union, common = set(), None
    for i in idxs:
        union |= refs[i]
        common = set(refs[i]) if common is None else (common & refs[i])
    low = max(-(-n // max_prompts), -(-len(union) // max_pictures))
    room = max_pictures - len(common or ())
    if room > 0:  # pictures every prompt uses ride in every message: the rest shares what is left
        low = max(low, -(-(len(union) - len(common)) // room))
    if len(best) <= low or n > 400:
        return best
    budget = [_limit(SEARCH_NODES, n, SEARCH_NODES // 10)]
    try:
        for count in range(max(1, low), len(best)):
            found = _search(idxs, refs, max_prompts, max_pictures, count, budget)
            if found is not None:
                return found
    except _TooMuch:
        pass
    return best


class _Done(Exception):
    pass


def _best_cut(idxs, refs, sizes, max_pictures, start=None, limit=None, any_cut=False):
    """The prompts in messages of exactly these sizes, inside the picture limit, with as few
    pictures uploaded in all as a search with a work limit finds. `start` is a cut of these sizes
    that is already known, or None. Returns the best cut found: `start` when nothing better came
    up, None when no cut was found at all (there is none, or the work limit ran out first).
    `limit` is the work limit (CUT_WORK when None); any_cut=True ends the search at the first cut
    that fits, whatever it uploads."""
    n = len(idxs)
    sizes = sorted(sizes, reverse=True)
    if n > 400 or sum(sizes) != n or not sizes or sizes[-1] < 1:
        return start
    users = {}
    for i in idxs:
        for p in refs[i]:
            users[p] = users.get(p, 0) + 1
    # a picture of u prompts is uploaded at least as often as the fewest messages that hold u prompts
    holds, room = [0] * (n + 1), 0
    for k, size in enumerate(sizes):
        for u in range(room + 1, room + size + 1):
            holds[u] = k + 1
        room += size
    low = sum(holds[u] for u in users.values())
    best = [None, start]
    if start is not None:
        cost = 0
        for m in start:
            pics = set()
            for i in m:
                pics |= refs[i]
            cost += len(pics)
        best[0] = cost
        if cost <= low:
            return start

    first = {}
    for i in idxs:
        first.setdefault(refs[i], i)
    order = sorted(idxs, key=lambda i: (-len(refs[i]), first[refs[i]], i))
    own = [sum(1 for p in refs[i] if users[p] == 1) for i in order]  # pictures no other prompt uses
    shared = [frozenset(p for p in refs[i] if users[p] > 1) for i in order]
    # position of the prompt before this one that is the same choice: the very same shared pictures
    # and as many own ones (two such prompts can change places and no message gains a picture)
    before, last = [], {}
    for pos in range(n):
        kind = (shared[pos], own[pos])
        before.append(last.get(kind, -1))
        last[kind] = pos
    rest_own, rest_shared, rest_kinds = [0] * (n + 1), [frozenset()] * (n + 1), [frozenset()] * (n + 1)
    for pos in range(n - 1, -1, -1):
        rest_own[pos] = rest_own[pos + 1] + own[pos]
        rest_shared[pos] = rest_shared[pos + 1] | shared[pos]
        rest_kinds[pos] = rest_kinds[pos + 1] | {shared[pos]}
    cheapest = {}

    def own_of(pos, count):
        """The fewest own pictures that `count` of the prompts from position pos on bring along."""
        sums = cheapest.get(pos)
        if sums is None:
            sums, total = [0], 0
            for v in sorted(own[pos:]):
                total += v
                sums.append(total)
            cheapest[pos] = sums
        return sums[count] if count < len(sums) else None

    bins = [[[], set(), size] for size in sizes]
    where = [0] * n
    seen = {}  # picture: how many messages hold it so far
    work = [CUT_WORK if limit is None else limit]

    def go(pos, cost):
        if work[0] <= 0:
            raise _TooMuch()
        if pos == n:
            if best[0] is None or cost < best[0]:
                best[0], best[1] = cost, [sorted(b[0]) for b in bins]
                if any_cut or cost <= low:
                    raise _Done()
            return
        if best[0] is not None:
            # every own picture still to come is one more upload, and so is every shared picture
            # that no message holds yet
            more = rest_own[pos]
            for p in rest_shared[pos]:
                if p not in seen:
                    more += 1
            if cost + more >= best[0]:
                work[0] -= 1
                return
        i, r = order[pos], refs[order[pos]]
        # prompts that are the same choice go in rising message order
        start_at = where[before[pos]] if before[pos] >= 0 else 0
        work[0] -= 1 + len(bins) - start_at
        empty_seen, cands = set(), []
        for k in range(start_at, len(bins)):
            b = bins[k]
            if len(b[0]) >= b[2]:
                continue
            new = len(r - b[1])
            total = len(b[1]) + new
            if total > max_pictures:
                continue
            if not b[0]:
                if b[2] in empty_seen:  # two empty messages of one size are the same choice
                    continue
                empty_seen.add(b[2])
            slots = b[2] - len(b[0]) - 1
            if slots > 0:
                # the message must still be filled: the prompts to come bring at least their own
                # pictures, and one of them brings its shared ones
                least = own_of(pos + 1, slots)
                if least is None:
                    continue
                pics = b[1] | r
                if total + least + min(len(s - pics) for s in rest_kinds[pos + 1]) > max_pictures:
                    continue
            cands.append((new, 1 if b[0] else 0, k))
        for new, _, k in sorted(cands):
            b = bins[k]
            old = b[1]
            added = r - old
            b[0].append(i)
            b[1] = old | r
            for p in added:
                seen[p] = seen.get(p, 0) + 1
            where[pos] = k
            go(pos + 1, cost + new)
            for p in added:
                if seen[p] == 1:
                    del seen[p]
                else:
                    seen[p] -= 1
            b[0].pop()
            b[1] = old

    try:
        go(0, 0)
    except (_TooMuch, _Done):
        pass
    return best[1]


def _balanced(idxs, refs, count, max_pictures):
    """`count` messages with sizes that differ by at most 1 (larger first), prompts that share
    pictures kept together. None when the picture limit does not let it come out that way. The
    quick cut is tried first; when it gets stuck, a search (with a work limit) looks for an even
    cut with few uploads, and when that runs out a longer search takes any even cut that fits,
    before the answer is None."""
    n = len(idxs)
    q, r = divmod(n, count)
    sizes = [q + 1] * r + [q] * (count - r)
    if q < 1:
        return None
    quick = _balanced_quick(idxs, refs, sizes, max_pictures)
    if quick is not None:
        return quick
    return (_best_cut(idxs, refs, sizes, max_pictures)
            or _best_cut(idxs, refs, sizes, max_pictures, limit=_limit(FIND_WORK, n, FIND_WORK // 5),
                         any_cut=True))


def _fewer_uploads(idxs, msgs, refs, max_pictures):
    """Rule 6 after the cut: the same message sizes with fewer pictures uploaded in all, when the
    swap pass or the search finds such a cut."""
    if len(msgs) < 2:
        return msgs
    msgs = _tidy(msgs, refs, max_pictures)
    return _best_cut(idxs, refs, [len(m) for m in msgs], max_pictures, start=msgs) or msgs


def _balanced_quick(idxs, refs, sizes, max_pictures):
    """One pass over the wanted sizes without going back; None when it gets stuck."""
    users = {}
    for i in idxs:
        for p in refs[i]:
            users.setdefault(p, set()).add(i)
    left, out = list(idxs), []
    for size in sizes:
        if size < 1 or not left:
            return None
        here = set(left)
        seed_pos = 0
        if size > 1:
            # start with a prompt that has enough picture-sharing prompts left to fill the message,
            # so a small rest of one cluster does not pull another cluster apart
            for pos, i in enumerate(left):
                mates = set()
                for p in refs[i]:
                    mates |= users[p]
                if len(mates & here) >= size:
                    seed_pos = pos
                    break
        msg = [left.pop(seed_pos)]
        pics = set(refs[msg[0]])
        while len(msg) < size:
            pos = _pick(left, pics, refs, max_pictures)
            if pos is None:
                return None
            i = left.pop(pos)
            msg.append(i)
            pics |= refs[i]
        out.append(sorted(msg))
    return out if not left else None


def _tidy(msgs, refs, max_pictures):
    """Rule 6 after the cut: two prompts of two messages change places as long as that lowers the
    number of pictures uploaded in all and keeps the picture limit. The message sizes stay as
    they are. With a work limit: a very large group is left as it was cut."""
    msgs = [list(m) for m in msgs]
    if len(msgs) < 2:
        return msgs
    use = []  # per message: {picture: how many of its prompts use it}
    for m in msgs:
        c = {}
        for i in m:
            for p in refs[i]:
                c[p] = c.get(p, 0) + 1
        use.append(c)

    def after(c, out_i, in_j):
        """Different pictures in a message once prompt out_i has left and prompt in_j has come."""
        size, rj = len(c), refs[in_j]
        for p in refs[out_i]:
            if c[p] == 1 and p not in rj:
                size -= 1
        for p in rj:
            if p not in c:
                size += 1
        return size

    def move(c, out_i, in_j):
        for p in refs[out_i]:
            if c[p] == 1:
                del c[p]
            else:
                c[p] -= 1
        for p in refs[in_j]:
            c[p] = c.get(p, 0) + 1

    work = TIDY_STEPS
    changed = True
    while changed and work > 0:
        changed = False
        for a in range(len(msgs)):
            for b in range(a + 1, len(msgs)):
                for x in range(len(msgs[a])):
                    for y in range(len(msgs[b])):
                        i, j = msgs[a][x], msgs[b][y]
                        if refs[i] == refs[j]:
                            continue
                        work -= 1
                        na, nb = after(use[a], i, j), after(use[b], j, i)
                        if na > max_pictures or nb > max_pictures:
                            continue
                        if na + nb < len(use[a]) + len(use[b]):
                            move(use[a], i, j)
                            move(use[b], j, i)
                            msgs[a][x], msgs[b][y] = j, i
                            changed = True
                if work <= 0:
                    break
            if work <= 0:
                break
    return [sorted(m) for m in msgs]


def _split_to(msgs, count):
    """Cut the largest message in two until there are `count` messages (a cut never breaks a limit)."""
    msgs = [list(m) for m in msgs]
    while len(msgs) < count:
        j = max(range(len(msgs)), key=lambda k: (len(msgs[k]), -k))
        if len(msgs[j]) < 2:
            break
        m = msgs.pop(j)
        half = (len(m) + 1) // 2
        msgs[j:j] = [m[:half], m[half:]]
    return msgs


def _even_out(msgs, refs, max_pictures):
    """One prompt at a time moves from a larger message into a smaller one, as long as two messages
    differ by 2 or more prompts and the picture limit lets the smaller one take a prompt of the
    larger one (the prompt that adds the fewest new pictures goes). No message grows past the
    largest one, and the number of messages stays."""
    msgs = [list(m) for m in msgs]
    pics = []
    for m in msgs:
        s = set()
        for i in m:
            s |= refs[i]
        pics.append(s)
    while True:
        moved = False
        small_first = sorted(range(len(msgs)), key=lambda k: (len(msgs[k]), k))
        for a in sorted(range(len(msgs)), key=lambda k: (-len(msgs[k]), k)):
            for b in small_first:
                if len(msgs[b]) > len(msgs[a]) - 2:
                    break
                best = None
                for i in msgs[a]:
                    new = len(refs[i] - pics[b])
                    if len(pics[b]) + new <= max_pictures and (best is None or (new, i) < best):
                        best = (new, i)
                if best is None:
                    continue
                i = best[1]
                msgs[a].remove(i)
                msgs[b].append(i)
                pics[b] |= refs[i]
                pics[a] = set()
                for j in msgs[a]:
                    pics[a] |= refs[j]
                moved = True
                break
            if moved:
                break
        if not moved:
            return [sorted(m) for m in msgs]


def _as_even(idxs, refs, filled, count, max_pictures):
    """`count` messages for a group that has no even cut inside the picture limit (or none was
    found): as even as the limit lets them. The filled cut is split to the count and evened out
    with single moves. Then an exact search (with a work limit) looks for a cut whose largest
    message is smaller, one prompt less at a time, and what it finds is evened out the same way."""
    msgs = _even_out(_split_to(filled, count), refs, max_pictures)
    n = len(idxs)
    low = -(-n // count)
    if n > 400:
        return msgs
    budget = [_limit(SEARCH_NODES, n, SEARCH_NODES // 10)]
    try:
        while True:
            top = max(len(m) for m in msgs)
            if top <= low:
                break
            found = _search(idxs, refs, top - 1, max_pictures, count, budget)
            if found is None:
                break
            msgs = _even_out(_split_to(found, count), refs, max_pictures)
    except _TooMuch:
        pass
    return msgs


def plan_messages(items, tabs=4, max_prompts=MAX_PROMPTS, max_pictures=MAX_PICTURES, spread=True,
                  spread_pictures=None):
    """Which prompts share a message, in send order.

    items: a sequence of dicts {"aspect": str or None, "refs": [picture, ...], "solo": bool};
    missing keys are allowed. Returns a list of messages; each message is a list of item indexes
    in rising order; every index is in exactly one message.

    1. A solo item (an edit) is one message.
    2. Only items with the same aspect share a message, and items with pictures never share a
       message with items without pictures.
    3. At most max_prompts prompts in a message.
    4. At most max_pictures DIFFERENT pictures in a message; a picture several prompts share counts
       once. A group that does not fit is cut into more messages, never sent over the limit. An
       item whose own pictures are more than the limit goes alone (see over_limit).
    5. spread=True: the prompts WITHOUT pictures are spread over the tabs: every message gets its
       own tab while tabs are free. The tabs that the solo items and the picture groups leave
       are shared out over these groups by prompt count (every group at least one message; a solo
       item takes one tab). A group of n prompts that got t tabs makes
       max(ceil(n / max_prompts), min(t, n)) messages: 6 prompts on 4 tabs are 2, 2, 1, 1.
       A group of prompts WITH pictures makes the FEWEST messages rules 3 and 4 allow, whatever
       the tabs, so a picture is uploaded as few times as possible: 9 variants of one picture
       are ONE message of 9 with one upload (not 3, 3, 3 on three tabs with three uploads), 12
       variants are 6 and 6, 25 variants are 9, 8, 8, and 6 plain prompts beside 9 variants on
       4 tabs are the one picture message plus 2, 2, 2. spread_pictures=True brings back the
       older cut: a picture group is raised to the tab count like a plain group (9 variants on
       4 tabs are 3, 2, 2, 2). If omitted, GEMWEB_SPREAD_REFS=1 enables this older behaviour.
       Both kinds of group have sizes that differ by at most 1, larger first (also when rule 4
       raised the count). The sizes are uneven only when no even cut fits the
       picture limit, or when a tangled group (about 20 prompts with many pictures each, or more)
       runs the search for one into its work limit. Then the messages are as even as the limit
       lets them be, never the filled cut: the largest message is as small as a search with a
       work limit finds, and no prompt is left that a message 2 or more prompts smaller could
       take. 9 prompts with their own picture plus 2 shared ones, and one prompt with 8 pictures
       of its own, are 5, 4 and 1 (not 8, 1 and 1). A run of one tab is cut the same way: 12
       prompts are 6 and 6; 9 prompts with their own picture plus 2 pictures all of them share
       are 5 and 4, both with the 2 shared pictures (7 and 6 uploads); 8 own pictures plus 4
       shared ones are 4 and 4.
    6. Prompts that share pictures go into the same message when the limits allow: after the cut,
       prompts change places between messages (the sizes stay) while that lowers the pictures
       uploaded in all. For small groups the result is the fewest uploads these sizes allow.
    7. spread=False: messages are filled up to max_prompts (rules 1 to 4 and 6 still hold): 12
       prompts are 10 and 2, whatever the tabs.
    8. The messages of the groups take turns in the send order (first message of every group, then
       the second of every group, ...), so with more groups than tabs every shape starts early.

    An odd value in an item counts as missing (refs that are not a picture or a list of pictures,
    an aspect that is not text). items that is not a row of items at all raises ValueError.
    """
    tabs = _whole(tabs, 4)
    if spread_pictures is None:
        spread_pictures = os.environ.get("GEMWEB_SPREAD_REFS", "").strip() == "1"
    max_prompts = _whole(max_prompts, MAX_PROMPTS)
    max_pictures = _whole(max_pictures, MAX_PICTURES)
    parsed = [_read_item(it) for it in _item_list(items)]
    refs = [p[1] for p in parsed]

    units, by_key = [], {}
    for i, (aspect, pictures, solo) in enumerate(parsed):
        if solo or len(pictures) > max_pictures:
            units.append({"idxs": [i], "alone": True, "count": 1})
            continue
        key = (bool(pictures), aspect)
        u = by_key.get(key)
        if u is None:
            u = by_key[key] = {"idxs": [], "alone": False, "pics": bool(pictures)}
            units.append(u)
        u["idxs"].append(i)

    groups = [u for u in units if not u["alone"]]
    for u in groups:
        n = len(u["idxs"])
        u["by_prompts"] = -(-n // max_prompts)
        if u["pics"]:
            u["min"] = _pack_min(u["idxs"], refs, max_prompts, max_pictures)
            u["count"] = len(u["min"])
        else:
            u["count"] = u["by_prompts"]

    total = sum(u["count"] for u in units)
    if spread:
        # one more message for the group whose messages are the largest, until every tab has one
        while total < tabs:
            best = None
            for u in groups:
                n, c = len(u["idxs"]), u["count"]
                if c >= n or (u["pics"] and not spread_pictures):
                    continue  # a picture group keeps its fewest messages: one upload less per message
                if best is None or n * best["count"] > len(best["idxs"]) * c:
                    best = u
            if best is None:
                break
            best["count"] += 1
            total += 1

    queues = []
    for u in units:
        if u["alone"]:
            msgs = [list(u["idxs"])]
        elif not u["pics"]:
            msgs = _even(u["idxs"], u["count"]) if spread else _full(u["idxs"], max_prompts)
        elif not spread:
            msgs = _fewer_uploads(u["idxs"], u["min"], refs, max_pictures)
        else:
            # the same on one tab as on several: an even cut, also when the picture limit made
            # more messages than the prompt count alone would
            msgs = _balanced(u["idxs"], refs, u["count"], max_pictures)
            if msgs is not None:
                msgs = _fewer_uploads(u["idxs"], msgs, refs, max_pictures)
            else:
                # no even cut: as even as the picture limit lets it be, never the filled cut as it is
                msgs = _as_even(u["idxs"], refs, u["min"], u["count"], max_pictures)
                while True:
                    # these sizes cut in input order (prompt 1 in the first message), when that fits
                    msgs = _balanced_quick(u["idxs"], refs, sorted(map(len, msgs), reverse=True),
                                           max_pictures) or msgs
                    msgs = _fewer_uploads(u["idxs"], msgs, refs, max_pictures)
                    # prompts that changed places may have made room for one more move
                    again = _even_out(msgs, refs, max_pictures)
                    if sorted(map(len, again)) == sorted(map(len, msgs)):
                        break
                    msgs = again
        queues.append(sorted((sorted(m) for m in msgs), key=lambda m: (-len(m), m[0])))

    out, turn = [], 0
    while True:
        took = False
        for q in queues:
            if turn < len(q):
                out.append(q[turn])
                took = True
        if not took:
            break
        turn += 1
    return out


# ---------------------------------------------------------------------------------------------
# Health of a run
# ---------------------------------------------------------------------------------------------

class Health:
    """What a run learned from the messages that ended. One per run.

        note(outcome)   once per message that ended:
            "image"      at least one picture came
            "error"      the message (batched or single) ended without any picture ("text" counts
                         the same)
            "limit"      Gemini said a usage limit is reached
            "policy"     Gemini refused the prompt
            "not_taken"  the page did not take the message (nothing was sent)
        tabs_allowed()  how many tabs may work now
        pause_s()       seconds the caller must still wait before the next send
        stop_reason()   None, or the text the run ends with
        snapshot()      the state as a dict, for the run log

    Errors in a row: at 2 the tabs are halved (never under 1) and a 20 s pause starts; at 4 one tab
    is left and a 60 s pause starts; at 6 with no picture in between the run stops. A limit reply
    stops the run at once. A policy reply says nothing about the service: the error count stays as
    it is. Three messages in a row the page did not take stop the run (any reply ends that row).
    A picture clears both rows and gives back one step of tabs (the allowed number doubles, up to
    the run's tabs). A pause that has started runs to its end."""

    SLOW_AT, SLOW_PAUSE_S = 2, 20.0
    ONE_TAB_AT, ONE_TAB_PAUSE_S = 4, 60.0
    STOP_AT = 6
    NOT_TAKEN_STOP = 3
    OUTCOMES = ("image", "error", "limit", "policy", "not_taken")

    def __init__(self, tabs=4, clock=time.monotonic):
        self.tabs = _whole(tabs, 4)
        self._clock = clock
        self._lock = threading.Lock()
        self._allowed = self.tabs
        self._errors = 0
        self._not_taken = 0
        self._pause_until = None
        self._pauses = 0
        self._stop = None
        self._counts = {k: 0 for k in self.OUTCOMES}

    def _pause(self, seconds):
        until = self._clock() + seconds
        if self._pause_until is None or until > self._pause_until:
            self._pause_until = until
        self._pauses += 1

    def note(self, outcome):
        kind = str(outcome or "").strip().lower()
        if kind == "text":
            kind = "error"
        with self._lock:
            if kind not in self._counts:
                self._counts["other"] = self._counts.get("other", 0) + 1
                return
            self._counts[kind] += 1
            if kind == "image":
                self._errors = 0
                self._not_taken = 0
                self._allowed = min(self.tabs, self._allowed * 2)
            elif kind == "error":
                self._not_taken = 0
                self._errors += 1
                if self._errors == self.SLOW_AT:
                    self._allowed = max(1, self._allowed // 2)
                    self._pause(self.SLOW_PAUSE_S)
                elif self._errors == self.ONE_TAB_AT:
                    self._allowed = 1
                    self._pause(self.ONE_TAB_PAUSE_S)
                if self._errors >= self.STOP_AT and self._stop is None:
                    self._stop = (f"Google's image step is not drawing now: {self._errors} messages in a "
                                  "row ended with an error reply and no picture. Nothing more is sent in "
                                  "this run. Run it again later.")
            elif kind == "limit":
                self._not_taken = 0
                if self._stop is None:
                    self._stop = ("Gemini says the usage limit is reached. Nothing more is sent in this "
                                  "run. Run it again when the limit has reset.")
            elif kind == "policy":
                self._not_taken = 0
            elif kind == "not_taken":
                self._not_taken += 1
                if self._not_taken >= self.NOT_TAKEN_STOP and self._stop is None:
                    self._stop = (f"The Gemini page did not take the message {self._not_taken} times in a "
                                  "row, so nothing was sent. Nothing more is tried in this run. Look at "
                                  "the Gemini tabs in Brave, then run it again.")

    def tabs_allowed(self):
        with self._lock:
            return max(1, min(self.tabs, self._allowed))

    def pause_s(self):
        with self._lock:
            if self._pause_until is None:
                return 0.0
            left = self._pause_until - self._clock()
            if left <= 0:
                self._pause_until = None
                return 0.0
            return float(left)

    def stop_reason(self):
        with self._lock:
            return self._stop

    def snapshot(self):
        pause = self.pause_s()
        with self._lock:
            return {
                "tabs": self.tabs,
                "tabs_allowed": max(1, min(self.tabs, self._allowed)),
                "errors_in_row": self._errors,
                "not_taken_in_row": self._not_taken,
                "pause_s": round(pause, 1),
                "pauses": self._pauses,
                "stop": self._stop,
                "counts": dict(self._counts),
            }


# ---------------------------------------------------------------------------------------------
# What kind of text reply this is (selectors.js holds the same lists in the same order)
# ---------------------------------------------------------------------------------------------

LIMIT_PHRASES = (
    "reached your limit", "reached the limit", "usage limit", "daily limit", "limit for image",
    "image generation limit", "try again tomorrow", "come back later", "quota",
    "too many requests", "too many image requests", "rate limit", "rate-limit", "slow down",
    "request limit", "reached your image", "run out of image", "out of credits", "limit resets",
    "limit will reset", "try again in ", "try again after ", "try again at ", "hit your limit",
    "hit the limit", "temporarily blocked", "unusual traffic",
)
POLICY_PHRASES = (
    "can't help with that", "cannot help with that", "can't create", "cannot create",
    "can't generate", "cannot generate", "unable to generate", "against my guidelines", "violat",
    "policy", "policies", "guidelines", "not able to help",
)
ERROR_PHRASES = (
    "encountered an error", "encountering an error", "hard time fulfilling", "something went wrong",
    "try again later",
)
_POLICY_HARD = ("against my guidelines", "violat", "policy", "policies", "guidelines")
_FOR_NOW = ("right now", "at the moment", "at this time", "temporar")


def classify_reply(text):
    """"limit" | "policy" | "error" | "text" for the text of a reply that has no picture.
    Mirror selectors.js, including its short temporary errors. A stated rule or limit always wins."""
    if text is None:
        return "text"
    low = re.sub(r"\s+", " ", str(text).lower()).replace("\u2019", "'").replace("\u2018", "'").replace("\u02bc", "'")
    if any(p in low for p in LIMIT_PHRASES):
        return "limit"
    if any(p in low for p in POLICY_PHRASES):
        if (len(low.strip()) <= 400 and any(p in low for p in _FOR_NOW)
                and not any(p in low for p in _POLICY_HARD) and "more image" not in low):
            return "error"
        return "policy"
    return "error" if any(p in low for p in ERROR_PHRASES) else "text"


# ---------------------------------------------------------------------------------------------
# The two small state files
# ---------------------------------------------------------------------------------------------

def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_json(path, data):
    """Write the whole file under another name, then swap it in. False when it could not be done."""
    path = str(path)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        for _ in range(5):
            try:
                os.replace(tmp, path)
                return True
            except PermissionError:  # another run has the file open for a moment
                time.sleep(0.05)
        return False
    except (OSError, TypeError, ValueError):
        return False
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _number(value):
    """A finite number, or None (True and False are not numbers here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _robot_file(state_dir):
    return os.path.join(str(state_dir), "robot_pause.json")


def note_robot_check(state_dir, now=None):
    """Google showed its robot check: every gemweb run on this machine pauses for ROBOT_PAUSE_S
    from now (the folder is made when it is missing). Returns the time the pause ends (seconds
    since the epoch), or None when the file could not be written. Never raises."""
    try:
        now = time.time() if now is None else float(now)
        until = now + ROBOT_PAUSE_S
        return until if _write_json(_robot_file(state_dir), {"until": until}) else None
    except Exception:
        return None


def robot_pause_left(state_dir, now=None):
    """Seconds of the robot-check pause still to run; 0.0 when there is none. A missing or broken
    file is 0.0. So is an end further away than one whole pause: this tool never writes one, so
    such a file is not believed (it would hold every run for an unknown time)."""
    try:
        data = _read_json(_robot_file(state_dir))
        until = _number(data.get("until")) if isinstance(data, dict) else None
        if until is None:
            return 0.0
        now = time.time() if now is None else float(now)
        left = until - now
        if left <= 0 or left > ROBOT_PAUSE_S + 1.0:
            return 0.0
        return float(min(left, ROBOT_PAUSE_S))
    except Exception:
        return 0.0


def _stats_file(state_dir):
    return os.path.join(str(state_dir), "speed_stats.json")


def _stats_rows(state_dir):
    data = _read_json(_stats_file(state_dir))
    if not isinstance(data, list):
        return []
    rows = []
    for row in data:
        if not isinstance(row, dict):
            continue
        size, seconds, images = _number(row.get("size")), _number(row.get("seconds")), _number(row.get("images"))
        if size is None or seconds is None or images is None or size < 1 or seconds < 0 or images < 0:
            continue
        rows.append(row)
    return rows


def record_message(state_dir, size, pictures, seconds, images, now=None):
    """Add one measured message: `size` prompts, `pictures` different attached pictures, `seconds`
    from send to the finished reply, `images` pictures that came. The file keeps the last
    STATS_KEEP messages. Returns True when it was written. Never raises (a run must not fail over
    its statistics)."""
    try:
        size, pictures, images = int(size), int(pictures or 0), int(images or 0)
        seconds = _number(seconds)
        if size < 1 or seconds is None or seconds < 0 or images < 0 or pictures < 0:
            return False
        rows = _stats_rows(state_dir)
        rows.append({"t": round(time.time() if now is None else float(now), 1), "size": size,
                     "pictures": pictures, "seconds": round(seconds, 2), "images": images})
        return _write_json(_stats_file(state_dir), rows[-STATS_KEEP:])
    except Exception:
        return False


def speed_table(state_dir):
    """{message size: {"n": measured messages that gave a picture, "s_per_image": seconds per
    picture (the middle value of those messages)}}. Empty when nothing was measured."""
    per = {}
    try:
        for row in _stats_rows(state_dir):
            images = int(row["images"])
            if images < 1:
                continue
            per.setdefault(int(row["size"]), []).append(float(row["seconds"]) / images)
    except Exception:
        return {}
    table = {}
    for size in sorted(per):
        vals = sorted(per[size])
        mid = len(vals) // 2
        middle = vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2.0
        table[size] = {"n": len(vals), "s_per_image": round(middle, 2)}
    return table


def suggest_size(state_dir, prompts, tabs):
    """The message size the measurements point to for `prompts` prompts on `tabs` tabs, or None
    when fewer than two sizes have MIN_SAMPLES measured messages each. Advisory only: the planner
    does not use it by itself."""
    try:
        prompts, tabs = int(prompts), max(1, int(tabs))
    except (TypeError, ValueError, OverflowError):
        return None
    if prompts < 1:
        return None
    known = {s: v["s_per_image"] for s, v in speed_table(state_dir).items()
             if v["n"] >= MIN_SAMPLES and v["s_per_image"] > 0 and 1 <= s <= min(MAX_PROMPTS, prompts)}
    if len(known) < 2:
        return None
    best, best_time = None, None
    for size in sorted(known, reverse=True):  # on a tie the larger size wins (fewer messages)
        messages = -(-prompts // size)
        rounds = -(-messages // tabs)  # the tabs work side by side, one round after another
        per_message = -(-prompts // messages)
        estimate = rounds * per_message * known[size]
        if best_time is None or estimate < best_time - 1e-9:
            best, best_time = size, estimate
    return best
