/* Offline/counts-only diagnostic. Separate DLL; no change to production pins. */
#include "../activity_decoder_continuous/activity_decoder.c"

#define AUDIT_CANDIDATES 16
#define AUDIT_SLOTS 128
#define AUDIT_BYTES (24ULL*1024*1024)
#define AUDIT_ROWS 400000
#define AUDIT_DETAIL_ROWS 4096

typedef struct {
 ad_u64 pid, count;
 ad_u32 event, table, shape, alternative_column;
} audit_hit;
typedef struct {
 ad_u64 production_target_rows, omitted_candidate_rows, omitted_other_rows;
 ad_u32 candidate_n, other_n, pids_n, pids[AUDIT_CANDIDATES];
 audit_hit candidates[AUDIT_SLOTS], others[AUDIT_SLOTS];
 ad_u32 detail_host, detail_system, detail_rows, detail_omitted;
 ad_row_fn detail_callback;
} audit_counts;

static ad_u32 event_name(ad_value *o){
 if(eq(o,"PresentedFrameStats"))return 1;
 if(eq(o,"CAMetalLayerMetadata"))return 2;
 if(eq(o,"ImageQueueInsert"))return 3;
 if(eq(o,"ImageQueueSample"))return 4;
 if(eq(o,"FrameUpdate"))return 5;
 return 0;
}
static int audit_row(void *user,ad_vm *v,ad_u32 table,ad_value *const *row,ad_u32 n){
 audit_counts *s=(audit_counts*)user;ad_table *t=&v->tables[table];
 ad_u32 kind,event=0,shape=0,alternative=0,i,*used;ad_u64 pid=0,*omitted;
 int idx;ad_value *proc,*first;int is_candidate=0;audit_hit *hits;
 (void)n;
 if(eq(t->name,"os-signpost"))kind=1;
 else if(eq(t->name,"os-signpost-arg"))kind=2;
 else return 0;
 idx=column(t,kind==1?"name":"signpost-name");
 if(idx>=0)event=event_name(row[idx]);
 if(!event){
  alternative=1;idx=column(t,kind==1?"signpost-name":"name");
  if(idx>=0)event=event_name(row[idx]);
  if(!event){idx=column(t,"event-name");if(idx>=0)event=event_name(row[idx]);}
 }
 if(!event)return 0;
 /* selected() only reads these borrowed pointers. */
 v->c.selection=1;if(selected(v,t,(ad_value **)row))s->production_target_rows++;v->c.selection=0;
 idx=column(t,"process");proc=idx<0?0:row[idx];
 if(proc&&proc->kind==2&&proc->n){
  first=children(proc)[0];
  if(small_uint(first,&pid)&&pid>0&&pid<2147483648ULL)shape=first->n<=8?1:3;
 }else if(small_uint(proc,&pid)&&pid>0&&pid<2147483648ULL)shape=2;
 if(!shape)pid=0;
 if(s->detail_callback&&kind==1&&!alternative&&shape==1&&
    ((pid==s->detail_host&&event==3)||(pid==s->detail_system&&(event==4||event==5)))){
  if(s->detail_rows<AUDIT_DETAIL_ROWS){
   s->detail_rows++;
   if(s->detail_callback(0,v,table,row,n))return 1;
  }else s->detail_omitted++;
 }
 for(i=0;i<s->pids_n;i++)if(s->pids[i]==pid){is_candidate=1;break;}
 hits=is_candidate?s->candidates:s->others;
 used=is_candidate?&s->candidate_n:&s->other_n;
 omitted=is_candidate?&s->omitted_candidate_rows:&s->omitted_other_rows;
 for(i=0;i<*used;i++)if(hits[i].pid==pid&&hits[i].event==event&&hits[i].table==kind&&
    hits[i].shape==shape&&hits[i].alternative_column==alternative){hits[i].count++;return 0;}
 if(*used>=AUDIT_SLOTS){(*omitted)++;return 0;}
 hits[*used]=(audit_hit){pid,1,event,kind,shape,alternative};(*used)++;return 0;
}

AD_API ad_u32 ad_emitter_audit_abi(void){return 2;}
AD_API ad_vm *ad_emitter_audit_create(ad_u32 target,const ad_u32 *pids,ad_u32 n,
                                     ad_malloc alloc,ad_free release,audit_counts *counts){
 ad_config c={16ULL*1024*1024,1024*1024,16ULL*1024*1024,64ULL*1024*1024,
              16384,256,131072,262144,64,32768,target,0};
 ad_vm *v;ad_u32 i;
 if(!counts||!pids||!n||n>AUDIT_CANDIDATES||!target)return 0;
 zero(counts,sizeof(*counts));counts->pids_n=n;
 for(i=0;i<n;i++)counts->pids[i]=pids[i];
 v=ad_create(&c,alloc,release,audit_row,counts);
 if(v){v->c.source_bytes=AUDIT_BYTES;v->c.selected_rows=AUDIT_ROWS;}
 return v;
}

AD_API int ad_emitter_audit_detail(ad_vm *v,ad_u32 host,ad_u32 system,ad_row_fn callback){
 audit_counts *s;
 if(!v||v->m.input_bytes||!host||!system||host==system||!callback)return 0;
 s=(audit_counts*)v->user;
 s->detail_host=host;s->detail_system=system;s->detail_callback=callback;
 return 1;
}
