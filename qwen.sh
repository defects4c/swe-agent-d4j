
for c in 10 20 30 50 80 100; do
  make run-batch BUGFILE=bugs_114.txt PARALLEL=4 MAX_CYCLES="$c"
done 




#sort -u bugs_114.txt | xargs -I {} -P 8 bash -c '
#bug="$1"
#for c in 10 20 30 50 80 100; do
#    make run-single BUG="$bug" MODEL="openai/Qwen/Qwen3.5-397B-A17B-FP8" MAX_CYCLES="$c"
#done
#' _ {}





#sort -u bugs_114.txt | xargs -I {} -P 8 bash -c '
#bug="$1"
#for c in 10 20 30 50 80 100; do
#    make run-direct BUG="$bug" MODEL="openai/Qwen/Qwen3.5-397B-A17B-FP8" MAX_CYCLES="$c"
#done
#' _ {}



