"""What one scenario added to a container's cumulative cgroup counters.

    python counters.py <name> <snapshot-before> <snapshot-after>

A snapshot holds "podinfo <pod> <restarts> [reason]" lines, "pod <pod>" (the one
read) and the output of `grep . memory.events cpu.stat ...`.
"""
import sys

KEYS = {'oom_kill': 'memory.events:oom_kill',
        'nr_throttled': 'cpu.stat:nr_throttled',
        'throttled_usec': 'cpu.stat:throttled_usec'}


def parse(text):
    pods, values, pod = {}, {}, None
    for line in text.splitlines():
        words = line.split()
        if len(words) >= 3 and words[0] == 'podinfo' and words[2].isdigit():
            pods[words[1]] = (int(words[2]), words[3] if len(words) > 3 else '')
        elif len(words) == 2 and words[0] == 'pod':
            pod = words[1]
        elif len(words) == 2 and words[1].isdigit():
            values[words[0]] = int(words[1])
    # exec failed: the only pod listed is the one
    if pod is None and len(pods) == 1:
        pod = next(iter(pods))
    return pod, pods.get(pod), values


def diff(before, after):
    old_pod, old_info, old = parse(before)
    pod, info, new = parse(after)
    result = dict.fromkeys(KEYS)
    result.update(restarts=None, note='')
    if info is None or old_info is None:
        result['note'] = 'no baseline or no pod information'
        return result

    restarts, reason = info
    replaced = pod != old_pod
    result['restarts'] = restarts - (0 if replaced else old_info[0])
    # a new container has new counters, starting at zero
    if replaced or result['restarts']:
        old = dict.fromkeys(KEYS.values(), 0)
        result['note'] = 'pod replaced' if replaced else 'container restarted'
        result['note'] += ' ({}); counters since then only'.format(reason or 'no reason')
    for name, key in KEYS.items():
        if key in old and key in new:
            result[name] = new[key] - old[key]
    # the kill that ended a container is gone with its counters
    if result['restarts'] and reason == 'OOMKilled':
        result['oom_kill'] = (result['oom_kill'] or 0) + 1
    return result


def describe(result):
    text = ' '.join('{}={}'.format(key, '?' if result[key] is None else result[key])
                    for key in list(KEYS) + ['restarts'])
    return text + (' [{}]'.format(result['note']) if result['note'] else '')


def main():
    name, before, after = sys.argv[1:]
    with open(before) as f, open(after) as g:
        print('{}: {}'.format(name, describe(diff(f.read(), g.read()))))


if __name__ == '__main__':
    main()
