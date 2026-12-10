#include <unistd.h>
#include "common.h"
int main(void) { for (;;) { spin_us(5000); usleep(45000); } }
