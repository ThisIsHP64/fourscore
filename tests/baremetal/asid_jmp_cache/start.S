/*
 * reset entry for the asid jump cache test, run from flash at address zero
 * on the qemu virt board (-bios), so with secure=on it starts in secure svc
 * like the phone's kernel does.
 */
    .syntax unified
    .arm
    .section .text.start, "ax"
    .global _start
_start:
    ldr sp, =__stack_top
    /* vectors live here too, so any unexpected exception reports and exits */
    ldr r0, =vectors
    mcr p15, 0, r0, c12, c0, 0
    isb
    bl main
    b semihost_exit

    .balign 32
vectors:
    b unexpected_exception
    b unexpected_exception
    b unexpected_exception
    b unexpected_exception
    b unexpected_exception
    b unexpected_exception
    b unexpected_exception
    b unexpected_exception

unexpected_exception:
    ldr sp, =__stack_top
    bl report_exception
    mov r0, #1
    b semihost_exit

/* r0 = 0 passes, anything else fails; semihosting sys_exit ends qemu */
    .global semihost_exit
semihost_exit:
    ldr r1, =0x20026
    cmp r0, #0
    ldrne r1, =0x20023
    mov r0, #0x18
    svc 0x123456
1:  b 1b
