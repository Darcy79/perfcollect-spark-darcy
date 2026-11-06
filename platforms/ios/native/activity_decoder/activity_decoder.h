#ifndef ACTIVITY_DECODER_H
#define ACTIVITY_DECODER_H
typedef unsigned char ad_u8;
typedef unsigned int ad_u32;
typedef unsigned long long ad_u64;
typedef __SIZE_TYPE__ ad_size;
#ifdef _WIN32
#define AD_API __declspec(dllexport)
#else
#define AD_API __attribute__((visibility("default")))
#endif
typedef void *(*ad_malloc)(ad_size);
typedef void (*ad_free)(void *);
typedef struct ad_vm ad_vm;
typedef struct ad_value ad_value;
typedef struct {
 ad_u64 source_bytes, message_bytes, value_bytes, live_bytes;
 ad_u32 stack_nodes, tables, nodes, edges, depth, selected_rows, target_pid, selection;
} ad_config;
typedef struct {
 ad_u64 input_bytes, operations, rows, message_rows, signpost_rows, signpost_arg_rows, selected_rows;
 ad_u64 live_bytes, peak_live_bytes, live_nodes, peak_nodes, live_edges, peak_edges;
 ad_u64 peak_stack, peak_tables, peak_depth, max_value_bytes, carry_bytes, peak_carry_bytes;
 ad_u64 seq, opcode_offset, error_code, error_actual, error_limit;
} ad_metrics;
/* Values and table pointers are borrowed only until the row callback returns.
   The VM owns immutable acyclic objects; copy adds a reference, not a byte copy.
   callback != 0 cancels with a preserved, fully decoded selected-row prefix. */
typedef int (*ad_row_fn)(void *, ad_vm *, ad_u32, ad_value *const *, ad_u32);
AD_API ad_vm *ad_create(const ad_config *,ad_malloc,ad_free,ad_row_fn,void *);
AD_API void ad_destroy(ad_vm *);
AD_API int ad_feed(ad_vm *,const ad_u8 *,ad_u64,ad_u64);
AD_API int ad_finish(ad_vm *);
AD_API int ad_reset(ad_vm *);
AD_API void ad_cancel(ad_vm *);
AD_API void ad_get_metrics(ad_vm *,ad_metrics *);
AD_API ad_u32 ad_kind(const ad_value *); /* 0 sentinel/None, 1 bytes, 2 tuple */
AD_API ad_u64 ad_length(const ad_value *);
AD_API const ad_u8 *ad_bytes(const ad_value *);
AD_API const ad_value *ad_child(const ad_value *,ad_u64);
AD_API const ad_value *ad_table_name(ad_vm *,ad_u32);
AD_API const ad_value *ad_table_columns(ad_vm *,ad_u32);
AD_API ad_u32 ad_abi_version(void);
#endif
