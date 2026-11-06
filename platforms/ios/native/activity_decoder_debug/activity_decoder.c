/* Offline differential instrumentation only; not used by capture. */
#include "../activity_decoder_stream/activity_decoder.c"
AD_API ad_u32 ad_debug_sp(ad_vm *v){return v->sp;}
AD_API ad_u32 ad_debug_nt(ad_vm *v){return v->nt;}
AD_API ad_value *ad_debug_value(ad_vm *v,ad_u32 i){return i<v->sp?v->stack[i]:0;}
/* A separate offline branch only. Do not continue the rejected prefix: resume
   only at a literal source reset, preserving the already defined table vector.
   The caller must retain the original failure and label the skipped span. */
AD_API int ad_debug_resume_wire_reset(ad_vm *v,const ad_u8 *data,ad_u64 n,ad_u64 seq){
 if(!v||v->m.error_code!=AD_DEBUG||v->carry_n||n<2||data[0]!=1||data[1]!=0x64)return 0;
 v->m.error_code=v->m.error_actual=v->m.error_limit=0;
 return ad_feed(v,data,n,seq);
}
