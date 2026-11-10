"""One scoped IORegistry RAM read; importing this module never imports an SDK."""
import asyncio
import time

SOURCE='diagnostics_relay.IORegistry.IODeviceTree:/chosen.dram-size'
UNIT_EVIDENCE='https://github.com/apple-oss-distributions/xnu/blob/main/osfmk/arm/arm_init.c'

class RamEncodingError(ValueError):pass

def dram_size(reply):
    if type(reply) is not dict:raise RamEncodingError('unknown_chosen_reply_type')
    name=reply.get('IORegistryEntryName',reply.get('name'))
    if name is not None and name!='chosen':raise RamEncodingError('unexpected_registry_node')
    candidates=[]
    if 'dram-size' in reply:candidates.append(reply['dram-size'])
    for key in ('IORegistryEntryProperties','properties'):
        properties=reply.get(key)
        if type(properties) is dict and 'dram-size' in properties and name=='chosen':candidates.append(properties['dram-size'])
    if len(candidates)!=1:raise RamEncodingError('missing_or_ambiguous_dram_size')
    raw=candidates[0]
    if type(raw) is bytes and len(raw)==8:
        value=int.from_bytes(raw,'little');native={'native_type':'bytes','native_hex':raw.hex(),'byte_order':'little'}
    elif type(raw) is int:
        value=raw;native={'native_type':'integer','native_value':raw,'byte_order':'already_decoded_integer'}
    else:raise RamEncodingError('unknown_dram_size_encoding')
    if not 0<value<=2**53-1:raise RamEncodingError('dram_size_range')
    return {'value':value,'unit':'bytes','source':SOURCE,'availability':'supported','reason':None,
        'scope':'device','statistic':'total_physical_dram','unit_evidence':UNIT_EVIDENCE,**native}

async def prepare_ram(client,factory,*,timeout=2):
    if type(timeout) not in (int,float) or not 0<timeout<=2:raise RamEncodingError('RAM query timeout bound')
    result={'value':None,'unit':'bytes','source':SOURCE,'availability':'unknown','reason':'not_observed'}
    service=None;started=time.perf_counter_ns();requests=0
    try:
        async with asyncio.timeout(timeout):
            service=factory(client)
            await service.connect()
            requests=1
            reply=await service.ioregistry(plane='IODeviceTree',name='chosen')
            result=dram_size(reply)
            del reply
    except Exception as exc:
        result['reason']=str(exc) if type(exc) is RamEncodingError else type(exc).__name__
    finally:
        if service is not None:
            try:
                async with asyncio.timeout(1):await service.close()
            except Exception as exc:
                result.update(value=None,availability='unknown',reason='cleanup_'+type(exc).__name__)
    result.update(query_count=requests,elapsed_ns=time.perf_counter_ns()-started)
    return result
