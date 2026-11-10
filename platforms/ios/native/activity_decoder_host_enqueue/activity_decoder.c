/* Opt-in continuous Activity VM. One parse, production selection plus host Insert. */
#include "../activity_decoder_continuous/activity_decoder.c"

typedef struct {
 ad_u32 initialized, kind;
 int name, process;
} enqueue_table;

typedef struct {
 ad_u64 primary_rows, enqueue_rows, enqueue_limit, enqueue_omitted;
 ad_u32 primary_limit, enabled;
 ad_row_fn primary, enqueue, reference;
 ad_u32 reference_host, reference_system, reference_packet_rows, reference_overflow;
 ad_u64 reference_rows, reference_seq;
 enqueue_table table[256];
} enqueue_selection;

static int enqueue_row(void *user,ad_vm *v,ad_u32 table,ad_value *const *row,ad_u32 n){
 enqueue_selection *s=(enqueue_selection*)user;
 enqueue_table *cached=&s->table[table];
 ad_table *t=&v->tables[table];
 ad_value *name,*process,*first;
 ad_u64 pid;
 int primary;
 if(!cached->initialized){
  cached->initialized=1;
  cached->kind=eq(t->name,"os-signpost")?1:eq(t->name,"os-signpost-arg")?2:0;
  if(cached->kind){
   cached->name=column(t,cached->kind==1?"name":"signpost-name");
   cached->process=column(t,"process");
   if(cached->name<0||cached->process<0)cached->kind=0;
  }
 }
 if(!cached->kind)return 0;
 name=row[cached->name];process=row[cached->process];
 if(!process||process->kind!=2||!process->n)return 0;
 first=children(process)[0];
 if(!first||first->n>8||!small_uint(first,&pid))return 0;
 if(cached->kind==1&&s->reference&&
    ((pid==s->reference_host&&eq(name,"ImageQueueInsert"))||
     (pid==s->reference_system&&eq(name,"ImageQueueSample")))){
  if(s->reference_seq!=v->m.seq){s->reference_seq=v->m.seq;s->reference_packet_rows=0;}
  if(s->reference_packet_rows>=512||s->reference_rows>=4000000){
   s->reference_overflow=1;s->reference=0;
  }else{
   s->reference_packet_rows++;s->reference_rows++;
   if(s->reference(0,v,table,row,n))s->reference=0;
  }
 }
 if(pid!=v->c.target_pid)return 0;
 /* Delegate primary selection to the reviewed selector, with its exact names. */
 v->c.selection=1;primary=selected(v,t,(ad_value**)row);v->c.selection=0;
 if(primary){
  if(s->primary_rows>=s->primary_limit){fail(v,AD_SELECTED,s->primary_rows+1,s->primary_limit);return 1;}
  s->primary_rows++;
  return s->primary?s->primary(0,v,table,row,n):0;
 }
 if(cached->kind==1&&eq(name,"ImageQueueInsert")){
  if(!s->enabled||s->enqueue_rows>=s->enqueue_limit){s->enqueue_omitted++;return 0;}
  s->enqueue_rows++;
  if(s->enqueue&&s->enqueue(0,v,table,row,n))s->enabled=0;
 }
 return 0;
}

AD_API ad_u32 ad_host_enqueue_abi(void){return 1;}
AD_API ad_u32 ad_host_enqueue_state_bytes(void){return sizeof(enqueue_selection);}
AD_API ad_vm *ad_host_enqueue_create(ad_u32 pid,ad_u64 input_quota,ad_u32 primary_limit,
 ad_u64 enqueue_limit,ad_malloc a,ad_free f,ad_row_fn primary,ad_row_fn enqueue,enqueue_selection *state){
 ad_config config={16ULL*1024*1024,1024*1024,16ULL*1024*1024,64ULL*1024*1024,
                   16384,256,131072,262144,64,32768,pid,0};
 ad_vm *v;
 if(!pid||pid>=2147483648U||!state||!input_quota||input_quota>CONTINUOUS_JSON_INTEGER_MAX||
    !primary_limit||!enqueue_limit||enqueue_limit>4000000||!primary||!enqueue)return 0;
 zero(state,sizeof(*state));state->enabled=1;state->primary=primary;state->enqueue=enqueue;
 state->primary_limit=primary_limit;state->enqueue_limit=enqueue_limit;
 v=ad_create(&config,a,f,enqueue_row,state);
 if(v){v->c.source_bytes=input_quota;v->c.selected_rows=4294967295U;}
 return v;
}

AD_API ad_u32 ad_host_queue_reference_enable(ad_vm *v,ad_u32 host,ad_u32 system,ad_row_fn callback){
 enqueue_selection *s;
 if(!v||!host||!system||host==system||!callback||v->m.input_bytes)return 0;
 s=(enqueue_selection*)v->user;
 s->reference_host=host;s->reference_system=system;s->reference=callback;
 return 1;
}

AD_API ad_u32 ad_host_queue_reference_overflow(ad_vm *v){
 return v?((enqueue_selection*)v->user)->reference_overflow:0;
}

AD_API void ad_host_queue_reference_disable(ad_vm *v){
 if(v)((enqueue_selection*)v->user)->reference=0;
}

AD_API void ad_host_enqueue_metrics(ad_vm *v,ad_metrics *m){
 ad_get_metrics(v,m);
 if(v&&m)m->selected_rows=((enqueue_selection*)v->user)->primary_rows;
}

AD_API void ad_host_enqueue_disable(ad_vm *v){
 if(v)((enqueue_selection*)v->user)->enabled=0;
}

AD_API ad_u64 ad_host_enqueue_omitted(ad_vm *v){
 return v?((enqueue_selection*)v->user)->enqueue_omitted:0;
}
