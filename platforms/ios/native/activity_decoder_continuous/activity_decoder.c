/* Continuous quotas and bounded storage of SDK-addressable table slots. */
#define AD_KEEP_ADDRESSABLE_TABLES_ONLY
#include "../activity_decoder_stream/activity_decoder.c"

#define CONTINUOUS_JSON_INTEGER_MAX 9007199254740991ULL
AD_API ad_u32 ad_continuous_abi_version(void){return 2;}
AD_API ad_vm *ad_continuous_create(const ad_config *c,ad_u64 input_quota,
 ad_u64 selected_quota,ad_malloc a,ad_free f,ad_row_fn cb,void *user){
 ad_vm *v;
 if(!input_quota||input_quota>CONTINUOUS_JSON_INTEGER_MAX||
    !selected_quota||selected_quota>4294967295ULL)return 0;
 /* ad_stream_create checks every original resident and per-feed limit. */
 v=ad_stream_create(c,a,f,cb,user);
 if(v){v->c.source_bytes=input_quota;v->c.selected_rows=(ad_u32)selected_quota;}
 return v;
}
AD_API int ad_continuous_feed(ad_vm *v,const ad_u8 *data,ad_u64 n,ad_u64 seq){
 return ad_stream_feed(v,data,n,seq);
}
