const {test}=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
const vm=require("node:vm");
const source=fs.readFileSync("frontend/js/verified-track-record.js","utf8");
const render=source.slice(source.indexOf("  function renderMonthly("),source.indexOf("  async function fetchSummary("));
function element(){return {children:[],style:{},textContent:"",appendChild(x){this.children.push(x)},replaceChildren(...x){this.children=x}}}
function rowsAt(date,monthly,yearly){
 const container=element();
 const context={document:{getElementById:()=>container,createElement:element},Date:class extends Date{constructor(){super(date)}},fmtSignedPercent:n=>n.toFixed(2)+"%"};
 vm.runInNewContext(render+"\nrenderMonthly(monthly,yearly)",{...context,monthly,yearly});
 return container.children[0].children[1].children.map(row=>row.children.map(cell=>cell.textContent));
}
test("UTC rollover retains prior year and creates blank new year",()=>{
 const monthly=[{period:"2026-11",return_percent:2},{period:"2026-12",return_percent:3},{period:"2027-01",return_percent:4}];
 const before=rowsAt("2026-12-31T23:59:59Z",monthly,[{period:"2026",return_percent:2}]);
 assert.equal(before.length,1);assert.equal(before[0][12],"—");
 const after=rowsAt("2027-01-01T00:00:00Z",monthly,[{period:"2026",return_percent:5.06}]);
 assert.equal(after.length,2);assert.equal(after[0][12],"3.00%");assert.equal(after[0][13],"5.06%");
 assert.equal(after[1][0],"2027");assert.ok(after[1].slice(1).every(x=>x==="—"));
 const feb=rowsAt("2027-02-01T00:00:00Z",monthly,[{period:"2026",return_percent:5.06},{period:"2027",return_percent:4}]);
 assert.equal(feb[1][1],"4.00%");assert.equal(feb[1][13],"4.00%");
});
test("subsequent years and empty verified history",()=>{
 const rows=rowsAt("2028-01-01T00:00:00Z",[{period:"2026-12",return_percent:0},{period:"2027-12",return_percent:null}],[]);
 assert.equal(rows[0][0],"2026");assert.equal(rows[0][12],"0.00%");assert.equal(rows[1][0],"2028");
 assert.equal(rowsAt("2029-01-01T00:00:00Z",[],[])[0][0],"2029");
});

test("month-end scheduler targets UTC midnight and handles long delays",()=>{
 const start=source.indexOf("  function monthBoundaryDelay("),end=source.indexOf("  let boundaryTimer;",start);
 const delay=vm.runInNewContext(source.slice(start,end)+"\nmonthBoundaryDelay",{Date});
 assert.equal(delay(new Date("2026-12-31T23:59:59.999Z")),1);
 assert.equal(delay(new Date("2027-01-01T00:00:00Z")),86400000);
 assert.equal(delay(new Date("2027-01-31T23:59:59Z")),1000);
 assert.equal(delay(new Date("2028-02-29T23:59:59Z")),1000);
});
test("boundary callback refreshes once at midnight, never before",()=>{
 const start=source.indexOf("  function monthBoundaryDelay("),end=source.indexOf("  buildUnifiedDisplay();",start);
 let now="2026-12-31T23:59:59Z",calls=0,callback,wait;
 const context={Date:class extends Date{constructor(){super(now)}},loadReturns:()=>calls++,clearTimeout:()=>{},setTimeout:(fn,ms)=>{callback=fn;wait=ms;return 1}};
 vm.runInNewContext(source.slice(start,end)+"\nscheduleMonthBoundary()",context);
 assert.equal(calls,0);assert.equal(wait,1000);
 now="2027-01-01T00:00:00Z";callback();assert.equal(calls,1);
 callback();assert.equal(calls,1);
});
