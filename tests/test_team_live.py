"""The update that brought teams must not break a session that is at work."""


def test_old_agents_and_messages_go_on(lane):
    s = lane()
    out = s.py("""
from lane.live import agents as A, attention, turn
a = A.Agent.__new__(A.Agent); a.__dict__.update(name='old', task='t', root='.', tags=[], status='working', report='', started=0, done=__import__('threading').Event(), quiet=False)
A.agents['old'] = a
attention.inbox.append({'text': 'x', 'wake': False, 'about': None, 'seen': None, 'later': False})
attention.release(); before = turn.engine
A.update({'name': 'old', 'status': 'done', 'report': 'fine'})
a.turn, a.report, turn.engine is before""")
    assert out == "(0, 'fine', True)"
