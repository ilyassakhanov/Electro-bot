"""Run N PRE scrapes in parallel, bypassing the bot and its cache.

Runs in the session-driver pod: python /code/sessions.py N
"""
import json
import sys
import threading
import time

import webbot


def scrape(results):
    start = time.monotonic()
    try:
        webbot.main()
        error = None
    except Exception as e:
        error = '{}: {}'.format(type(e).__name__, e)[:500]
    results.append((time.monotonic() - start, error))


def main():
    parallel = int(sys.argv[1])
    webbot.read_file = lambda: {}
    webbot.cache_file = lambda response: None
    results = []
    threads = [threading.Thread(target=scrape, args=(results,)) for _ in range(parallel)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    errors = [error for _, error in results if error]
    print(json.dumps({'parallel': parallel, 'ok': parallel - len(errors), 'errors': errors,
                      'seconds': sorted(round(seconds, 2) for seconds, _ in results)}))


if __name__ == '__main__':
    main()
