"""Small isolated baseline/candidate measurements for the SQLParse pilot."""
import json
import statistics
import sys
import time
import timeit

import sqlparse
from sqlparse.keywords import find_delimited_spans


def workloads():
    ordinary = "SELECT id, name FROM users WHERE active = 1;\n"
    complex_sql = (
        "WITH recent AS (SELECT u.id, count(*) AS n FROM users u "
        "JOIN events e ON e.user_id = u.id WHERE e.created_at > '2025-01-01' "
        "GROUP BY u.id) SELECT id FROM recent WHERE n > 2;\n"
    )
    comment = "/* pilot comment payload */\n"
    dollar = "SELECT $body$payload with ; SELECT and /* delimiters */$body$;\n"
    return {
        "find_plain_256k": (lambda: find_delimited_spans(ordinary * 6000), ordinary * 6000),
        "find_comment_dense_256k": (lambda: find_delimited_spans(comment * 9000), comment * 9000),
        "find_dollar_dense_256k": (lambda: find_delimited_spans(dollar * 2500), dollar * 2500),
        "tokenize_ordinary_256k": (lambda: list(sqlparse.lexer.tokenize(ordinary * 6000)), ordinary * 6000),
        "parse_complex_100": (lambda: sqlparse.parse(complex_sql * 100), complex_sql * 100),
        "parse_dollar_100": (lambda: sqlparse.parse(dollar * 100), dollar * 100),
    }


def main():
    mode = sys.argv[1]
    results = {}
    for name, (fn, text) in workloads().items():
        fn()  # Warm imports and parser singleton outside timed samples.
        samples = timeit.repeat(fn, repeat=9, number=5)
        results[name] = {
            "median_seconds_per_call": statistics.median(samples) / 5,
            "samples_seconds_per_call": [sample / 5 for sample in samples],
            "input_bytes": len(text.encode("utf-8")),
            "mode": mode,
        }
    print(json.dumps({"version": sqlparse.__version__, "results": results}, indent=2))


if __name__ == "__main__":
    main()
