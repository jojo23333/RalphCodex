# Expected Outputs

## `single_thread_sequential`
- Files:
  - `artifacts/sequential/step1.txt`
  - `artifacts/sequential/step2.txt`
  - `artifacts/sequential/final.txt`
- Final task state: `done`

## `parallel_branching`
- Files:
  - `artifacts/parallel/prep.txt`
  - `artifacts/parallel/model_a.txt`
  - `artifacts/parallel/model_b.txt`
  - `artifacts/parallel/ensemble.txt`
- Scheduler behavior:
  - `par_step_2_model_a` and `par_step_3_model_b` dispatched in parallel when workers >= 2
- Final task state: `done`

## `retry_to_dead`
- Expected transition sequence:
  - `pending -> running -> failed -> pending -> running -> failed -> dead`
- Final task state: `dead`
