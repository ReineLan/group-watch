"""Bounded messages, candidates and rollback for incoming batches."""
from collections import Counter, OrderedDict, deque
from copy import deepcopy
from contextlib import contextmanager
from statistics import median
import uuid

from group_watch.monitoring.rules import repeat_key, reply_ids

PROTECTED_POST_WINDOW = 2 * 60 * 60


def message_rhythm(context, evidence, user_id):
    """Measure the observed span before trimming the prompt to nearby messages."""
    ids = set(evidence)
    indices = [i for i, row in enumerate(context)
               if row['user_id'] == user_id and row['message_id'] in ids]
    if len(indices) < 2 or len(indices) != len(ids):
        return None
    rows = [context[i] for i in indices]
    gaps = [b['time'] - a['time'] for a, b in zip(rows, rows[1:])]
    comparable = Counter(key for row in rows if (key := repeat_key(row)))
    others = [r['user_id'] for r in context[indices[0]:indices[-1]+1] if r['user_id'] != user_id]
    run = longest = 1
    for a, b in zip(indices, indices[1:]):
        run = run + 1 if b == a + 1 else 1
        longest = max(longest, run)
    stats = dict(
        count=len(rows), span_seconds=round(rows[-1]['time']-rows[0]['time'], 3),
        longest_run=longest, other_messages=len(others), other_senders=len(set(others)),
        own_non_evidence=indices[-1]-indices[0]+1-len(rows)-len(others),
        min_gap_seconds=round(min(gaps), 3), median_gap_seconds=round(median(gaps), 3),
        max_gap_seconds=round(max(gaps), 3),
        image_messages=sum('image' in r.get('media', ()) for r in rows),
        face_messages=sum(bool({'face','mface','sticker'}.intersection(r.get('media', ()))) for r in rows),
        text_only_messages=sum(bool(r.get('text','').strip()) and not set(r.get('media', ())) - {'reply'}
                               for r in rows),
    )
    most = max(comparable.values(), default=0)
    if most > 1:
        stats['same_content_max'] = most
    return stats


class MessageWindow:
    def __init__(self):
        self.messages = OrderedDict()
        self.candidates = OrderedDict()
        self.cooldowns = OrderedDict()
        self.activity = {}
        self.protected_posts = OrderedDict()

    @contextmanager
    def atomic_batch(self):
        saved=deepcopy((self.messages,self.candidates,self.cooldowns,self.activity,self.protected_posts))
        try:
            yield
        except Exception:
            self.messages,self.candidates,self.cooldowns,self.activity,self.protected_posts=saved
            raise


    def insert_message(self, msg, now):
        self._prune_memory(now)
        key=(msg['group_id'],msg['message_id'])
        if key in self.messages:
            return False
        self.messages[key]=(now,msg)
        self.activity.setdefault(msg['group_id'],deque(maxlen=50000)).append((now,msg['time']))
        while len(self.messages)>20000:
            self.messages.popitem(last=False)
        return True


    def window(self, group, start, end, limit=500):
        return sorted((msg for _,msg in self.messages.values() if msg['group_id']==group and start<=msg['time']<=end),
                      key=lambda m:m['time'])[-limit:]


    def remember_protected_post(self, msg, now):
        self._prune_protected_posts(now)
        key = msg['group_id'], msg['message_id']
        row = {k: msg[k] for k in ('group_id', 'message_id', 'user_id', 'time')}
        row.update(text=msg['text'][:300], media=list(dict.fromkeys(msg['media'])), mentions=[])
        self.protected_posts.setdefault(key, (now, row))
        while len(self.protected_posts) > 512:
            self.protected_posts.popitem(last=False)

    def protected_context(self, msg, account):
        return sorted((row for _, row in self.protected_posts.values()
                       if row['group_id'] == msg['group_id'] and row['user_id'] == account
                       and row['message_id'] != msg['message_id']
                       and msg['time'] - PROTECTED_POST_WINDOW <= row['time'] <= msg['time']),
                      key=lambda row: row['time'])

    def _prune_protected_posts(self, now):
        while self.protected_posts and next(iter(self.protected_posts.values()))[0] < now - PROTECTED_POST_WINDOW:
            self.protected_posts.popitem(last=False)

    def candidate(self, msg, rule, evidence, context, cooldown, now):
        key=(msg['group_id'],msg['user_id'],rule)
        if self.cooldowns.get(key,float('-inf'))>now-cooldown:
            return False
        self.cooldowns[key]=now
        selected=[x for x in context if x['message_id'] in evidence][-30:]
        if rule in ('abuse', 'lanyin_attack'):
            quoted = set().union(*(reply_ids(row) for row in selected)) - set(evidence)
            selected.extend([row for row in context if row['message_id'] in quoted][-8:])
        selected_ids = {row['message_id'] for row in selected}
        neighbors=[x for x in context[-12:] if x['message_id'] not in selected_ids]
        ident=uuid.uuid4().hex
        self.candidates[ident]=dict(id=ident,group_id=msg['group_id'],user_id=msg['user_id'],rule=rule,created=now,
            evidence=evidence,context=sorted(selected+neighbors,key=lambda x:x['time']),state='pending',reason='',attempts=0,next_try=0,error='')
        if rule in ('repeat', 'flood'):
            self.candidates[ident]['rhythm'] = message_rhythm(context, evidence, msg['user_id'])
        while len(self.candidates)>1000:
            self.candidates.popitem(last=False)
        return ident


    def _prune_memory(self, now):
        self._prune_protected_posts(now)
        while self.messages and next(iter(self.messages.values()))[0]<now-300:
            self.messages.popitem(last=False)
        for key,case in list(self.candidates.items()):
            if case['created']<now-3600 or case['attempts']>=3:
                self.candidates.pop(key,None)
        for key,at in list(self.cooldowns.items()):
            if at<now-300:
                self.cooldowns.pop(key,None)
        for rows in self.activity.values():
            while rows and rows[0][0]<now-86400:
                rows.popleft()
