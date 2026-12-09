import {decode} from "@toon-format/toon";
import fs from "fs";
const cases = JSON.parse(fs.readFileSync(0,"utf8"));
console.log(JSON.stringify(cases.map(t=>{try{return {ok:decode(t)}}catch(e){return {err:String(e)}}})));
