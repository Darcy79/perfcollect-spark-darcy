#include "activity_decoder.h"
/* No CRT imports. All allocator calls are native function pointers supplied by
   the host. No host/Python callback occurs on the per-opcode allocation path. */
struct ad_value { ad_u64 refs, n; ad_u32 kind, depth; };
typedef struct { ad_value *name,*columns; ad_u32 message; } ad_table;
struct ad_vm {
 ad_config c; ad_metrics m; ad_malloc alloc; ad_free release;
 ad_row_fn row; void *user; ad_value **stack; ad_table *tables;
 ad_u32 sp,nt,cancelled; ad_u8 *carry; ad_u64 carry_n,carry_cap,carry_words;
};
enum { AD_CONFIG=1,AD_MEMORY=2,AD_INPUT=3,AD_OPCODE=4,AD_STACK=5,AD_TABLE=6,
       AD_VALUE=7,AD_DEPTH=8,AD_NODES=9,AD_EDGES=10,AD_SELECTED=11,AD_CANCEL=12,
       AD_TRUNCATED=13,AD_DEBUG=14,AD_OVERFLOW=15 };
static void zero(void *p,ad_u64 n){ ad_u8 *b=(ad_u8*)p;while(n--)*b++=0; }
static void copy(void *d,const void *s,ad_u64 n){ad_u8 *a=(ad_u8*)d;const ad_u8 *b=(const ad_u8*)s;while(n--)*a++=*b++;}
/* Clang may lower aggregate copies to these freestanding symbols. */
void *memcpy(void *d,const void *s,ad_size n){copy(d,s,n);return d;}
void *memset(void *d,int value,ad_size n){ad_u8 *b=(ad_u8*)d;while(n--)*b++=(ad_u8)value;return d;}
static int fail(ad_vm *v,ad_u64 code,ad_u64 actual,ad_u64 limit){
 if(!v->m.error_code){v->m.error_code=code;v->m.error_actual=actual;v->m.error_limit=limit;}return 0;
}
static void *reserve(ad_vm *v,ad_u64 n){
 ad_u64 *p;
 if(n>((ad_u64)(ad_size)-1)-8 || n+8>v->c.live_bytes || v->m.live_bytes>v->c.live_bytes-n-8){fail(v,AD_MEMORY,n,v->c.live_bytes);return 0;}
 p=(ad_u64*)v->alloc((ad_size)(n+8));if(!p){fail(v,AD_MEMORY,n,v->c.live_bytes);return 0;}*p=n;
 v->m.live_bytes+=n+8;if(v->m.live_bytes>v->m.peak_live_bytes)v->m.peak_live_bytes=v->m.live_bytes;return p+1;
}
static void discard(ad_vm *v,void *p){if(p){ad_u64 *b=(ad_u64*)p-1;v->m.live_bytes-=*b+8;v->release(b);}}
static ad_value **children(ad_value *o){return (ad_value**)(o+1);}
static ad_u8 *bytes(ad_value *o){return (ad_u8*)(o+1);}
static void retain(ad_value *o){if(o)o->refs++;}
static void drop(ad_vm *v,ad_value *o){
 ad_u64 i;if(!o || --o->refs)return;
 if(o->kind==2){for(i=0;i<o->n;i++)drop(v,children(o)[i]);v->m.live_edges-=o->n;}
 v->m.live_nodes--;discard(v,o);
}
static ad_value *node(ad_vm *v,ad_u32 kind,ad_u64 n,ad_u32 depth){
 ad_u64 extra;ad_value *o;
 if(v->m.live_nodes>=v->c.nodes){fail(v,AD_NODES,v->m.live_nodes+1,v->c.nodes);return 0;}
 if(depth>v->c.depth){fail(v,AD_DEPTH,depth,v->c.depth);return 0;}
 if(kind==1 && n>v->c.value_bytes){fail(v,AD_VALUE,n,v->c.value_bytes);return 0;}
 if(kind==2 && (n>v->c.edges || v->m.live_edges>v->c.edges-n)){fail(v,AD_EDGES,v->m.live_edges+n,v->c.edges);return 0;}
 if(kind==2 && n>((ad_u64)-1)/sizeof(void*)){fail(v,AD_OVERFLOW,n,((ad_u64)-1)/sizeof(void*));return 0;}
 extra=kind==2?n*sizeof(void*):n;
 if(extra>((ad_u64)-1)-sizeof(ad_value)){fail(v,AD_OVERFLOW,extra,((ad_u64)-1)-sizeof(ad_value));return 0;}
 o=(ad_value*)reserve(v,sizeof(ad_value)+extra);if(!o)return 0;
 o->refs=1;o->kind=kind;o->n=n;o->depth=depth;v->m.live_nodes++;
 if(v->m.live_nodes>v->m.peak_nodes)v->m.peak_nodes=v->m.live_nodes;
 if(kind==2){v->m.live_edges+=n;if(v->m.live_edges>v->m.peak_edges)v->m.peak_edges=v->m.live_edges;}
 if(depth>v->m.peak_depth)v->m.peak_depth=depth;
 if(kind==1 && n>v->m.max_value_bytes)v->m.max_value_bytes=n;
 return o;
}
static int push(ad_vm *v,ad_value *o){
 if(v->sp==v->c.stack_nodes){drop(v,o);return fail(v,AD_STACK,v->sp+1,v->c.stack_nodes);}
 v->stack[v->sp++]=o;if(v->sp>v->m.peak_stack)v->m.peak_stack=v->sp;return 1;
}
static int eq(ad_value *o,const char *s){ad_u64 i=0;if(!o||o->kind!=1)return 0;
 while(s[i]){if(i>=o->n||bytes(o)[i]!=(ad_u8)s[i])return 0;i++;}return i==o->n||bytes(o)[i]==0;
}
static int small_uint(ad_value *o,ad_u64 *n){ad_u64 i;*n=0;
 if(!o||o->kind!=1||o->n>9||(o->n==9&&bytes(o)[8]))return 0;
 for(i=0;i<o->n&&i<8;i++)*n|=((ad_u64)bytes(o)[i])<<(8*i);return 1;
}
static int column(ad_table *t,const char *name){ad_u64 i;
 for(i=0;i<t->columns->n;i++)if(eq(children(t->columns)[i],name))return (int)i;return -1;
}
static int has_large(ad_value *o){ad_u64 i;if(!o)return 0;if(o->kind==1)return o->n>8192;
 for(i=0;i<o->n;i++)if(has_large(children(o)[i]))return 1;return 0;
}
static int selected(ad_vm *v,ad_table *t,ad_value **row){
 int p,n;ad_u64 pid;ad_value *proc;ad_u64 i;
 if(v->c.selection==0)return 1;
 if(v->c.selection==2){for(i=0;i<t->columns->n;i++)if(has_large(row[i]))return 1;return 0;}
 if(!(eq(t->name,"os-signpost")||eq(t->name,"os-signpost-arg")))return 0;
 p=column(t,"process");n=column(t,eq(t->name,"os-signpost-arg")?"signpost-name":"name");
 if(p<0||n<0)return 0;proc=row[p];
 if(!proc||proc->kind!=2||!proc->n||!children(proc)[0]||children(proc)[0]->n>8||!small_uint(children(proc)[0],&pid)||pid!=v->c.target_pid)return 0;
 if(eq(t->name,"os-signpost-arg"))return eq(row[n],"PresentedFrameStats");
 return eq(row[n],"PresentedFrameStats")||eq(row[n],"CAMetalLayerMetadata");
}
static void clear_state(ad_vm *v){ad_u32 i;
 while(v->sp)drop(v,v->stack[--v->sp]);
 for(i=0;i<v->nt;i++){drop(v,v->tables[i].name);drop(v,v->tables[i].columns);zero(&v->tables[i],sizeof(ad_table));}
 v->nt=0;discard(v,v->carry);v->carry=0;v->carry_n=0;v->carry_cap=0;v->carry_words=0;v->m.carry_bytes=0;
}
AD_API ad_vm *ad_create(const ad_config *c,ad_malloc a,ad_free f,ad_row_fn cb,void *user){
 ad_vm *v;if(!c||!a||!f||!c->source_bytes||c->source_bytes>16*1024*1024||
 !c->message_bytes||c->message_bytes>1024*1024||c->message_bytes>c->source_bytes||
 !c->value_bytes||c->value_bytes>c->source_bytes||!c->live_bytes||c->live_bytes>128*1024*1024||
 !c->stack_nodes||c->stack_nodes>65536||!c->tables||c->tables>256||
 !c->nodes||c->nodes>1048576||!c->edges||c->edges>1048576||!c->depth||c->depth>64||
 !c->selected_rows||c->selected_rows>65536||c->selection>2)return 0;
 if(c->live_bytes<sizeof(ad_vm))return 0;
 v=(ad_vm*)a(sizeof(ad_vm));if(!v)return 0;zero(v,sizeof(ad_vm));v->c=*c;v->alloc=a;v->release=f;v->row=cb;v->user=user;v->m.live_bytes=sizeof(ad_vm);v->m.peak_live_bytes=sizeof(ad_vm);
 v->stack=(ad_value**)reserve(v,(ad_u64)c->stack_nodes*sizeof(ad_value*));
 v->tables=(ad_table*)reserve(v,(ad_u64)c->tables*sizeof(ad_table));
 if(!v->stack||!v->tables){ad_destroy(v);return 0;}zero(v->tables,(ad_u64)c->tables*sizeof(ad_table));return v;
}
AD_API void ad_destroy(ad_vm *v){if(v){clear_state(v);discard(v,v->stack);discard(v,v->tables);v->release(v);}}
AD_API int ad_reset(ad_vm *v){if(!v)return 0;clear_state(v);zero(&v->m,sizeof(v->m));
 v->m.live_bytes=sizeof(ad_vm)+(ad_u64)v->c.stack_nodes*sizeof(void*)+(ad_u64)v->c.tables*sizeof(ad_table)+16;
 v->m.peak_live_bytes=v->m.live_bytes;v->cancelled=0;return 1;}
AD_API void ad_cancel(ad_vm *v){if(v)v->cancelled=1;}
AD_API void ad_get_metrics(ad_vm *v,ad_metrics *m){if(v&&m)*m=v->m;}
AD_API ad_u32 ad_abi_version(void){return 1;}
AD_API ad_u32 ad_kind(const ad_value *o){return o?o->kind:0;}
AD_API ad_u64 ad_length(const ad_value *o){return o?o->n:0;}
AD_API const ad_u8 *ad_bytes(const ad_value *o){return o&&o->kind==1?(const ad_u8*)(o+1):0;}
AD_API const ad_value *ad_child(const ad_value *o,ad_u64 i){return o&&o->kind==2&&i<o->n?((ad_value**)(o+1))[i]:0;}
AD_API const ad_value *ad_table_name(ad_vm *v,ad_u32 t){return v&&t<v->nt?v->tables[t].name:0;}
AD_API const ad_value *ad_table_columns(ad_vm *v,ad_u32 t){return v&&t<v->nt?v->tables[t].columns:0;}
AD_API int ad_finish(ad_vm *v){if(!v||v->m.error_code)return 0;
 if(v->cancelled)return fail(v,AD_CANCEL,1,0);
 if(v->carry_n)return fail(v,AD_TRUNCATED,v->carry_n,0);return 1;}
AD_API int ad_feed(ad_vm *v,const ad_u8 *data,ad_u64 n,ad_u64 seq){
 const ad_u8 *b=data;ad_u8 *grown;ad_u64 size=n,pos=0,start=0,j,k,words=0,bits,out_n,bit,reference,cap,remaining;
 ad_u32 word,op,count,depth,in_push=0,owned=0;ad_value *o;ad_table *t;ad_value **row;
 if(!v||v->m.error_code)return 0;v->m.seq=seq;v->m.opcode_offset=0;
 if(v->cancelled)return fail(v,AD_CANCEL,1,0);
 if((!data&&n)||n>v->c.message_bytes)return fail(v,AD_INPUT,n,v->c.message_bytes);
 if(n>v->c.source_bytes||v->m.input_bytes>v->c.source_bytes-n)return fail(v,AD_INPUT,v->m.input_bytes+n,v->c.source_bytes);
 v->m.input_bytes+=n;
 if(v->carry_n){
  if(v->carry_n>v->c.source_bytes-n)return fail(v,AD_INPUT,v->carry_n+n,v->c.source_bytes);
  size=v->carry_n+n;cap=v->carry_cap;
  if(size>cap){while(cap<size){cap=cap>v->c.source_bytes/2?v->c.source_bytes:cap*2;}
   grown=(ad_u8*)reserve(v,cap);if(!grown)return 0;copy(grown,v->carry,v->carry_n);discard(v,v->carry);v->carry=grown;v->carry_cap=cap;}
  copy(v->carry+v->carry_n,data,n);b=v->carry;owned=1;
 }
 while(pos<size){
  start=pos;words=0;in_push=0;v->m.opcode_offset=start;if(v->cancelled){fail(v,AD_CANCEL,1,0);break;}
  if(size-pos<2)goto incomplete;
  word=b[pos]|((ad_u32)b[pos+1]<<8);pos+=2;op=word>>8;
  if(word>=0x8000){
   in_push=1;words=1;
   if(start==0 && v->carry_words){words=v->carry_words;pos=words*2;word=0x8000;}
   while((word>>14)!=3){if(size-pos<2)goto incomplete;word=b[pos]|((ad_u32)b[pos+1]<<8);pos+=2;
    if(word<0x8000){fail(v,AD_OPCODE,word,0x8000);goto done;}words++;}
   if(words>((ad_u64)-1)/14){fail(v,AD_OVERFLOW,words,0);break;}
   bits=words*14;out_n=bits/8+1;
   o=node(v,1,out_n,1);if(!o)break;zero(bytes(o),out_n);
   /* Direct bit packing, O(input bytes). No arbitrary-precision integer. */
   bit=0;for(j=0;j<words;j++){word=b[start+2*j]|((ad_u32)b[start+2*j+1]<<8);
    for(k=0;k<14;k++,bit++)if(word&(1U<<(13-k)))bytes(o)[bit>>3]|=(ad_u8)(1U<<(7-(bit&7)));}
   if(!push(v,o))break;
   v->carry_words=0;in_push=0;
  }else if(op==0x64){
   /* SDK reset clears stack only; the table vector remains append-only. */
   while(v->sp)drop(v,v->stack[--v->sp]);
  }else if(op==0x68){if(!push(v,0))break;
  }else if(op==0x69){
   count=word&255;if(count==255){fail(v,AD_OPCODE,word,0);break;}
   /* Python [-0:] means the whole stack; preserve its observed VM semantics. */
   if(count==0)count=v->sp;
   if(count>v->sp){fail(v,AD_STACK,count,v->sp);break;}depth=1;
   for(j=v->sp-count;j<v->sp;j++)if(v->stack[j]&&v->stack[j]->depth+1>depth)depth=v->stack[j]->depth+1;
   o=node(v,2,count,depth);if(!o)break;
   for(j=0;j<count;j++)children(o)[j]=v->stack[v->sp-count+j];v->sp-=count;
   if(!push(v,o))break;
  }else if(op==0x65){
   count=word&255;
   if(count==255){if(!v->sp||!small_uint(v->stack[v->sp-1],&reference)||!reference){fail(v,AD_STACK,0,1);break;}
    reference--;drop(v,v->stack[--v->sp]);if(reference>=v->sp){fail(v,AD_STACK,reference,v->sp);break;}
   }else{if(count>=v->sp){fail(v,AD_STACK,count,v->sp);break;}reference=v->sp-count-1;}
   o=v->stack[reference];retain(o);if(!push(v,o))break;
  }else if(op==1){
   if(v->sp<4){fail(v,AD_STACK,4,v->sp);break;}
   if(v->nt>=v->c.tables
#ifdef AD_KEEP_ADDRESSABLE_TABLES_ONLY
      && v->nt!=256
#endif
     ){fail(v,AD_TABLE,v->nt+1,v->c.tables);break;}
   row=&v->stack[v->sp-4];
   if(!row[2]||row[2]->kind!=1||!row[3]||row[3]->kind!=2||!row[3]->n){fail(v,AD_TABLE,1,0);break;}
   for(j=0;j<row[3]->n;j++)if(!children(row[3])[j]||children(row[3])[j]->kind!=1){fail(v,AD_TABLE,j,0);break;}
   if(v->m.error_code)break;
#ifdef AD_KEEP_ADDRESSABLE_TABLES_ONLY
   /* The pinned SDK appends definitions; END_ROW addresses only the first
      256 slots. Validate and consume later definitions without retaining them. */
   if(v->nt==256){
    for(j=0;j<4;j++)drop(v,row[j]);
    v->sp-=4;v->m.operations++;continue;
   }
#endif
   t=&v->tables[v->nt];t->name=row[2];t->columns=row[3];retain(t->name);retain(t->columns);t->message=column(t,"message")>=0;
   for(j=0;j<4;j++)drop(v,row[j]);v->sp-=4;v->nt++;if(v->nt>v->m.peak_tables)v->m.peak_tables=v->nt;
  }else if(op==2){
   count=word&255;if(count>=v->nt){fail(v,AD_TABLE,count,v->nt);break;}t=&v->tables[count];
   if(t->columns->n>v->sp){fail(v,AD_STACK,t->columns->n,v->sp);break;}row=&v->stack[v->sp-t->columns->n];
   v->m.rows++;if(t->message)v->m.message_rows++;
   if(eq(t->name,"os-signpost"))v->m.signpost_rows++;
   if(eq(t->name,"os-signpost-arg"))v->m.signpost_arg_rows++;
   if(selected(v,t,row)){
    if(v->m.selected_rows>=v->c.selected_rows){fail(v,AD_SELECTED,v->m.selected_rows+1,v->c.selected_rows);break;}
    v->m.selected_rows++;if(v->row&&v->row(v->user,v,count,row,(ad_u32)t->columns->n)){fail(v,AD_CANCEL,1,0);break;}}
   for(j=0;j<t->columns->n;j++)drop(v,row[j]);v->sp-=(ad_u32)t->columns->n;
  }else if(op==0x6a){count=word&255;if(count>v->sp){fail(v,AD_STACK,count,v->sp);break;}while(count--)drop(v,v->stack[--v->sp]);
  }else if(op==0x6b){
   reference=0;if(!v->sp||!small_uint(v->stack[v->sp-1],&reference)||reference!=v->sp-1){fail(v,AD_DEBUG,v->sp,reference);break;}drop(v,v->stack[--v->sp]);
  }else if(op!=5){fail(v,AD_OPCODE,word,0);break;}
  v->m.operations++;
 }
 goto done;
 incomplete:
 remaining=size-start;v->carry_words=in_push?words:0;
 if(!owned){cap=256;if(cap>v->c.source_bytes)cap=v->c.source_bytes;
  while(cap<remaining)cap=cap>v->c.source_bytes/2?v->c.source_bytes:cap*2;
  v->carry=(ad_u8*)reserve(v,cap);if(!v->carry)goto done;v->carry_cap=cap;}
 copy(v->carry,b+start,remaining);v->carry_n=remaining;v->m.carry_bytes=remaining;
 if(remaining>v->m.peak_carry_bytes)v->m.peak_carry_bytes=remaining;
 return 1;
 done:
 if(!v->m.error_code){discard(v,v->carry);v->carry=0;v->carry_n=0;v->carry_cap=0;v->carry_words=0;v->m.carry_bytes=0;}
 return v->m.error_code==0;
}
