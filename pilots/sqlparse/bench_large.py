"""Full-parse timing on larger one-process workloads."""
import json
import statistics
import sys
import timeit

import sqlparse

ordinary = "SELECT id, name FROM users WHERE active = 1;\n"
dollar = "SELECT $body$payload with ; SELECT and /* delimiters */$body$;\n"
comment = "SELECT 1 /* ordinary comment */;\n"
workloads = {
    "parse_ordinary_1000": ordinary * 1000,
    "parse_dollar_1000": dollar * 1000,
    "parse_comment_1000": comment * 1000,
}
results = {}
for name, text in workloads.items():
    call = lambda text=text: sqlparse.parse(text)
    call()
    samples = timeit.repeat(call, repeat=7, number=1)
    results[name] = {
        "median_seconds": statistics.median(samples),
        "samples_seconds": samples,
        "input_bytes": len(text.encode()),
    }
print(json.dumps({"version": sqlparse.__version__, "mode": sys.argv[1], "results": results}, indent=2))
