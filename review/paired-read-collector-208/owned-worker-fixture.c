#include <pthread.h>
#include <unistd.h>
static void *worker(void *unused) {
    (void)unused;
    sleep(8);
    return 0;
}
int main(void) {
    pthread_t thread;
    if (pthread_create(&thread, 0, worker, 0)) return 2;
    pthread_exit(0);
}
