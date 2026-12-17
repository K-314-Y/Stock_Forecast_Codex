"""Manual research CLI. No scheduler, network calls, backdating, or model switches."""
import argparse

from .engine import create_freezes, save_outcome, save_ranking
from .metrics import save_review
from .storage import read_json


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('freeze', help='create the two immutable research specifications')
    for name in ('ranking', 'outcome'):
        p = sub.add_parser(name)
        p.add_argument('--snapshot', required=True, help='raw provider-neutral input JSON')
    p = sub.add_parser('review')
    p.add_argument('--review-id', required=True)
    args = parser.parse_args(argv)
    if args.action == 'freeze':
        for scanner, path in create_freezes().items():
            print(scanner, path)
    elif args.action == 'ranking':
        print(save_ranking(read_json(args.snapshot)))
    elif args.action == 'outcome':
        print(save_outcome(read_json(args.snapshot)))
    else:
        print(save_review(args.review_id))


if __name__ == '__main__':
    main()
