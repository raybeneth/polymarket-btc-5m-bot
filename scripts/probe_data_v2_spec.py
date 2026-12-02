"""
Read-only: download the full Polymarket Data API v2 OpenAPI spec and print every
endpoint with its parameters, plus the global conventions (pagination, rate
limits). GET only, stdlib only, no credentials. Saves the raw spec to /tmp.

Usage:  python3 scripts/probe_data_v2_spec.py
"""
import json
import urllib.request

URL = 'https://data-api.polymarket.com/v2/openapi.json'
H = {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'}
OUT = '/tmp/polymarket_data_v2_openapi.json'


def resolve(spec, p):
    if isinstance(p, dict) and '$ref' in p:
        node = spec
        for k in p['$ref'].lstrip('#/').split('/'):
            node = node.get(k, {})
        return node
    return p


def main():
    req = urllib.request.Request(URL, headers=H)
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read().decode('utf-8')
    open(OUT, 'w', encoding='utf-8').write(raw)
    spec = json.loads(raw)
    print('saved', OUT, len(raw), 'bytes')
    print('\n== info.description ==')
    print(spec.get('info', {}).get('description', ''))
    print('\n== endpoints ==')
    for path, item in spec.get('paths', {}).items():
        for method, op in item.items():
            if method not in ('get', 'post', 'put', 'delete') or not isinstance(op, dict):
                continue
            params = []
            for p in list(item.get('parameters', [])) + list(op.get('parameters', [])):
                p = resolve(spec, p)
                params.append('{}{}({})'.format(p.get('name'), '*' if p.get('required') else '', p.get('in')))
            print('{} {} - {}'.format(method.upper(), path, op.get('summary', '')))
            print('    params: ' + ', '.join(params))
            if any(k in path for k in ('trades', 'activity', 'positions')):
                print('    desc: ' + str(op.get('description', ''))[:1200])


if __name__ == '__main__':
    main()
