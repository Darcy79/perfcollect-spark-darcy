/* Additive long-profile adapter. The accepted ABI-1 source is not edited.
   Protocol tables/stack/references/carry persist for the whole connection. */
#include "../activity_decoder/activity_decoder.c"

#define STREAM_INPUT (384ULL*1024*1024)
#define STREAM_CARRY_INPUT (20ULL*1024*1024)
AD_API ad_u32 ad_stream_abi_version(void){return 1;}
AD_API ad_u64 ad_stream_input_quota(void){return STREAM_INPUT;}
AD_API ad_vm *ad_stream_create(const ad_config *c,ad_malloc a,ad_free f,ad_row_fn cb,void *user){
 ad_vm *v;
 if(!c||c->source_bytes!=16ULL*1024*1024||c->message_bytes!=1024*1024||
 c->value_bytes!=16ULL*1024*1024||c->live_bytes!=64ULL*1024*1024||
 c->stack_nodes!=16384||c->tables!=256||c->nodes!=131072||c->edges!=262144||
 c->depth!=64||c->selected_rows!=32768||c->selection!=1||!c->target_pid)return 0;
 v=ad_create(c,a,f,cb,user);
 if(v)v->c.source_bytes=STREAM_INPUT; /* Cumulative bytes only; resident limits unchanged. */
 return v;
}
AD_API int ad_stream_feed(ad_vm *v,const ad_u8 *data,ad_u64 n,ad_u64 seq){
 if(v&&(v->carry_n>STREAM_CARRY_INPUT||n>STREAM_CARRY_INPUT-v->carry_n))
  return fail(v,AD_INPUT,v->carry_n+n,STREAM_CARRY_INPUT);
 return ad_feed(v,data,n,seq);
}
