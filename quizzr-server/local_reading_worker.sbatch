#!/bin/bash

#SBATCH --job-name=earudite-local-verifier
#SBATCH --account=nexus
#SBATCH --partition=tron
#SBATCH --qos=default
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=2
#SBATCH --mem=8G
#SBATCH --time=01:00:00
#SBATCH --signal=B:TERM@120
#SBATCH --output=/fs/clip-quiz/tasnim/earudite-new/quizzr-server/instance/worker_logs/local-verifier-%j.log

set -eo pipefail
umask 077

source /fs/clip-quiz/tasnim/qb2nq_folder/temp_qb2nq/temp/miniconda3/etc/profile.d/conda.sh

conda activate earudite

cd /fs/clip-quiz/tasnim/earudite-new

set -a
source .env.local
set +a

export HF_HOME=/fs/clip-scratch/tasnim/huggingface_cache
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1

export OMP_NUM_THREADS="${SLURM_CPUS_PER_TASK:-2}"
export OPENBLAS_NUM_THREADS=1
export MKL_NUM_THREADS=1

echo "===== EARUDITE VERIFICATION WORKER ====="
echo "Started: $(date)"
echo "Slurm job: $SLURM_JOB_ID"
echo "Compute node: $(hostname)"

exec python -u quizzr-server/run_local_reading_worker.py \
    --cpu-threads "${SLURM_CPUS_PER_TASK:-2}" \
    --drain
