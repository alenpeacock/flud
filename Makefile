test:
	poetry run pytest -vv -m "not stress"

test-integration:
	poetry run pytest -vv -m integration

test-stress:
	poetry run pytest -vv -m stress

test-all:
	poetry run pytest -vv

benchmark-fileops:
	poetry run python3 flud/test/fileop_benchmark.py \
		--nodes 24 \
		--workloads single,large,bulk \
		--net-latency-ms 20-150 \
		--net-jitter-ms 15 \
		--bw-mbps 100 \
		--kill-nodes 4 \
		--disaster-sample 3

benchmark-fileops-quick:
	poetry run python3 flud/test/fileop_benchmark.py \
		--in-process \
		--nodes 12 \
		--workloads tiny,normal,bulk-small \
		--single-count 2 \
		--bulk-small-count 20

benchmark-compare:
	poetry run python3 flud/test/bench_compare.py $(BEFORE) $(AFTER)

benchmark-dht:
	poetry run python3 flud/test/dht_benchmark.py \
		--nodes 12 \
		--clients 3 \
		--ops-per-phase 10 \
		--concurrency 5 \
		--warmup-ops 15 \
		--key-count 60
