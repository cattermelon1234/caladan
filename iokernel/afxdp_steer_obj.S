/*
 * afxdp_steer_obj.S - embeds the compiled XDP steering program in iokerneld
 *
 * The Makefile builds iokernel/bpf/afxdp_steer.bpf.o first; the path is
 * relative to the repository root, where make runs the assembler.
 */

	.section .rodata
	.balign 8
	.global afxdp_steer_obj
afxdp_steer_obj:
	.incbin "iokernel/bpf/afxdp_steer.bpf.o"
	.global afxdp_steer_obj_end
afxdp_steer_obj_end:

	.section .note.GNU-stack,"",@progbits
