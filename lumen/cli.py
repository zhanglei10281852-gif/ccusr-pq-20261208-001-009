
import argparse
import json
from pathlib import Path
import sys
import tempfile
from urllib.parse import urlsplit

import httpx
import uvicorn

from .api import create_app
from .exercise import run_exercise
from .model import DomainError
from .requests import FrameDelivery
from .verify import inspect_package
from .wire import canonical, parse_ndjson


def local_service(value):
    try:
        address = urlsplit(value)
        port = address.port
    except ValueError as exc:
        raise argparse.ArgumentTypeError('输入无效的本地服务地址') from exc
    if (address.scheme != 'http' or address.hostname not in ('127.0.0.1', '::1', 'localhost')
            or not port or address.username or address.password or address.path not in ('', '/')
            or address.query or address.fragment):
        raise argparse.ArgumentTypeError('请输入带端口的展台回环地址')
    return value.rstrip('/')


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write_json(path, value):
    with path.open('x', encoding='utf-8', newline='\n') as output:
        output.write(canonical(value)+'\n')


def web(args, method, path, **kwargs):
    with httpx.Client(base_url=args.url, trust_env=False, timeout=8) as client:
        result = client.request(method, path, **kwargs)
    if not result.is_success:
        raise RuntimeError(f'{path} [{result.status_code}] {result.text}')
    return result.json()


def load_capture(args):
    records = parse_ndjson(args.source.read_bytes())
    frames = [FrameDelivery.model_validate(row).model_dump() for row in records]
    if not frames:
        raise RuntimeError('没有可送入的设备原件')
    return web(args, 'POST', '/frames/bundle', json={'frames': frames})


def download_handoff(args):
    params = {'destination': args.destination}
    handoff = web(args, 'GET', f'/handoffs/{args.name}', params=params)
    frames = []
    for source in handoff['manifest']['sources']:
        frames.append(web(args, 'GET', f'/handoffs/{args.name}/frames/{source["event"]}', params=params))
    verdict = inspect_package(handoff, frames, args.destination, args.sha256)
    write_json(args.output, {'handoff': handoff, 'frames': frames})
    return dict(verdict, path=str(args.output))


def verify_handoff(args):
    package = read_json(args.source)
    return inspect_package(package['handoff'], package['frames'], args.destination, args.sha256)


def serve(args):
    uvicorn.run(create_app(args.database), host='127.0.0.1', port=args.port, access_log=False)


def demo(args):
    if args.database:
        result = run_exercise(args.database)
    else:
        with tempfile.TemporaryDirectory(prefix='lumen-') as location:
            result = run_exercise(Path(location) / 'exhibit.sqlite3')
    if args.package:
        write_json(args.package, result['package'])
    return {key: value for key, value in result.items() if key != 'package'}


def remote(root, command, callback):
    parser = root.add_parser(command)
    parser.add_argument('--url', type=local_service, default='http://127.0.0.1:8082')
    parser.set_defaults(handler=callback)
    return parser


def recipient_args(parser):
    parser.add_argument('--destination', required=True)
    parser.add_argument('--sha256', required=True)


def parser():
    top = argparse.ArgumentParser(description='微光展台现场运行与交接核验')
    sub = top.add_subparsers(dest='action', required=True)
    server = sub.add_parser('serve')
    server.add_argument('--database', type=Path, required=True)
    server.add_argument('--port', type=int, default=8082)
    server.set_defaults(handler=serve)
    run = sub.add_parser('exercise')
    run.add_argument('--database', type=Path)
    run.add_argument('--package', type=Path)
    run.set_defaults(handler=demo)
    replay = remote(sub, 'intake', load_capture)
    replay.add_argument('source', type=Path)
    download = remote(sub, 'download', download_handoff)
    download.add_argument('name')
    download.add_argument('output', type=Path)
    recipient_args(download)
    verify = sub.add_parser('verify')
    verify.add_argument('source', type=Path)
    recipient_args(verify)
    verify.set_defaults(handler=verify_handoff)
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = args.handler(args)
    except (OSError, DomainError, RuntimeError, httpx.RequestError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if result is not None:
        print(canonical(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
