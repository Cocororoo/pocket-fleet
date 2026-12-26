"""Stands in for the `claude` binary: speaks just enough stream-json for agentctl.

A message containing SLEEP keeps the turn busy for a while; FAIL ends it with an error.
"""
import json
import sys
import time

args = sys.argv[1:]
if args[:1] == ['agents']:
    print('[]')
    sys.exit()
if args[:2] == ['auth', 'status']:
    print(json.dumps({'loggedIn': True, 'apiProvider': 'firstParty'}))
    sys.exit()


def out(**event):
    print(json.dumps(event), flush=True)


session = args[args.index('--resume') + 1] if '--resume' in args else 'session-0001'
out(type='system', subtype='init', session_id=session, model='fake')
for line in sys.stdin:
    message = json.loads(line)
    if message['type'] != 'user':
        continue
    text = message['message']['content'][0]['text']
    out(type='user', isReplay=True)
    out(type='assistant', message={'content': [{'type': 'tool_use', 'name': 'Bash', 'input': {'description': 'working'}}]})
    if 'SLEEP' in text:
        time.sleep(3)
    if 'FAIL' in text:
        out(type='result', subtype='error', is_error=True, result='it broke')
    else:
        out(type='result', subtype='success', is_error=False, result=f'{session} did: {text}', num_turns=1)
