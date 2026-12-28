/*
 * bare metal check that an event always wakes a core that sleeps in wfe. two cores hand a turn back and
 * forth, and each sleeps until the other's sev. no interrupt or event stream is on, so a single lost
 * wake-up stops the program and the test runs into its time limit.
 */
#include <stdint.h>

#define UART_DR ((volatile uint32_t *)0x09000000)
#define PSCI_CPU_ON 0x84000003u
#define ROUNDS 300000u

void second_core(void);
int psci_call(uint32_t function, uint32_t core, uint32_t entry, uint32_t context);

static volatile uint32_t turn, rounds;

static void put_str(const char *s)
{
    while (*s) {
        *UART_DR = (uint32_t)*s++;
    }
}

static void wait_for_turn(uint32_t mine)
{
    while (turn != mine) {
        __asm__ volatile("wfe" ::: "memory");
    }
}

static void give_turn(uint32_t other)
{
    turn = other;
    __asm__ volatile("dsb\n\tsev" ::: "memory");
}

void second_main(void)
{
    for (;;) {
        wait_for_turn(1);
        rounds++;
        give_turn(0);
    }
}

int main(void)
{
    turn = 0;
    rounds = 0;
    if (psci_call(PSCI_CPU_ON, 1, (uint32_t)second_core, 0) != 0) {
        put_str("FAIL second core did not start\n");
        return 1;
    }
    for (uint32_t i = 0; i < ROUNDS; i++) {
        give_turn(1);
        wait_for_turn(0);
    }
    if (rounds != ROUNDS) {
        put_str("FAIL rounds\n");
        return 1;
    }
    put_str("PASS\n");
    return 0;
}
