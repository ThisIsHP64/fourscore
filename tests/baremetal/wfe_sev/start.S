/*
 * reset entry for the wfe and sev test, run from flash at address zero on the qemu virt board (-bios).
 * the second core is started through psci and enters at second_core.
 */
    .syntax unified
    .arm
    .section .text.start, "ax"
    .global _start
_start:
    ldr sp, =__stack_top
    bl main
    b semihost_exit

    .global second_core
second_core:
    ldr sp, =__stack_top - 0x10000
    bl second_main
1:  b 1b

/* r0 psci cpu_on, r1 core, r2 entry, r3 context; returns the psci status */
    .global psci_call
psci_call:
    hvc #0
    bx lr

/* r0 = 0 passes, anything else fails; semihosting sys_exit ends qemu */
semihost_exit:
    ldr r1, =0x20026
    cmp r0, #0
    ldrne r1, =0x20023
    mov r0, #0x18
    svc 0x123456
1:  b 1b
