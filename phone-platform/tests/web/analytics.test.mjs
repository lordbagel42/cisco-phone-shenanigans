import test from 'node:test';
import assert from 'node:assert/strict';
import {sessionAnalytics} from '../../web/analytics.js';
const now = Date.UTC(2026,8,20,12,30);
test('counts seconds and ISO timestamps, excludes missing and future dates',()=>{
 const data=sessionAnalytics([{created:now/1000},{created:new Date(now-3600000).toISOString()},{created:null},{created:'invalid'},{created:(now+60000)/1000}],24,now);
 assert.equal(data.total,2);assert.equal(data.missing,2);assert.equal(data.bins.length,24);
});
test('current and prior windows do not double count boundaries',()=>{
 const start=Date.UTC(2026,8,19,13);
 const data=sessionAnalytics([{created:start/1000},{created:(start-1)/1000},{created:(start-86400000)/1000},{created:(start-86400001)/1000}],24,now);
 assert.equal(data.total,1);assert.equal(data.previous,2);
});
test('empty windows remain zero across all supported ranges',()=>{
 for(const [hours,bins] of [[24,24],[168,7],[720,30]]) {
  const result=sessionAnalytics([],hours,now);assert.equal(result.bins.length,bins);assert.equal(result.total,0);assert.equal(result.previous,0);
 }
});
