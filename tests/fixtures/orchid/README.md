# Friday's Orchid contract fixtures

The execution and plan schemas are paired with the adjacent Orchid checkout. Their canonical digests live in [orchid_contract.py](../../../friday/executors/orchid_contract.py). [producer.json](producer.json) identifies the exercised consumer inputs, producer inputs and real producer responses. The input hashes cover the files enumerated in [exercise_orchid.py](../../../scripts/exercise_orchid.py), including local edits. They do not certify a deployment.

The small valid and invalid example documents are unit fixtures for [fake_orchid.py](../../fake_orchid.py). Keep them distinct from the captured producer evidence.

From the Friday checkout, use the local environments with matching Python versions.

```sh
python3 -B scripts/check_orchid_pair.py --orchid ../orchid --proof
.venv/bin/python -IB scripts/exercise_orchid.py --orchid ../orchid
```

For a deliberate contract upgrade, review both schema changes and update the affected test examples. Run `python3 -B scripts/check_orchid_pair.py --orchid ../orchid --sync` only when replacing the schema copies and regenerating their pins. After any change to a fingerprinted input, exercise the intended pair with `--record` to refresh producer evidence, then re-run the proof and both suites. Review the changed fixture together with its source.
