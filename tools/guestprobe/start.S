@ entry for an ios 5 executable. ios 5 dyld only knows LC_UNIXTHREAD, so the program
@ needs crt1's job: dyld jumps here with sp at argc, then argv, a null, envp, a null, apple.
    .syntax unified
    .text
    .align 2
    .globl start
    .arm
start:
    ldr r0, [sp]            @ argc
    add r1, sp, #4          @ argv
    add r4, r0, #1
    add r2, r1, r4, lsl #2  @ envp follows argv and its null
    mov r3, r2
1:  ldr r4, [r3], #4        @ apple follows envp and its null
    cmp r4, #0
    bne 1b
    bic sp, sp, #7          @ aapcs wants 8 byte stack alignment at calls
    blx _main
    blx _exit
