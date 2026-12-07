// Reference only: Wi-Fi configuration redacted. Do not flash this copy.
#include <Arduino.h>
#include <WiFi.h>
#include <Wire.h>
#include <ArduinoJson.h>
#include "esp_camera.h"
#include "img_converters.h"
#include "esp_err.h"
#include <stdlib.h>
#include <atomic>
#include "esp_http_server.h"
#include "sdkconfig.h"
#if defined(CONFIG_SCCB_HARDWARE_I2C_PORT1) && CONFIG_SCCB_HARDWARE_I2C_PORT1
#define LCD_BUS Wire
#else
#define LCD_BUS Wire1
#endif

// Fixed wiring, no profile selection. Start stopped on every reboot.
constexpr int PROFILE=2; // fixed onboard wiring; no web profiles
constexpr int pendingProfile=0;
constexpr int STAGE=3;
constexpr bool USE_TEMP=true, USE_LCD=true;
constexpr bool USE_ULTRA=true, USE_EXP=false, USE_METAL=false, USE_BUZZER=false;
// Copy TEMP_ACTIVE_LOW from your working V5 sketch if you changed it.
constexpr bool TEMP_ACTIVE_LOW=true, METAL_ACTIVE_LOW=true;
constexpr bool BUZZER_ACTIVE_HIGH=true; // unused in onboard build
constexpr int A=12,B=2,C=14; // IN1, IN2+IN4, IN3
constexpr int TEMP_PIN=15,METAL_PIN=13,BUZZER_PIN=4;
constexpr int TRIG_PIN=4,ECHO_PIN=13; // ONLY with verified safe ECHO level
constexpr int LCD_SDA=3,LCD_SCL=1;
// 0 = scan standard addresses, or set your verified LCD address.
constexpr uint8_t LCD_FIXED_ADDR=0;
constexpr uint32_t AUTO_LEASE_MS=2500, RANGE_MAX_AGE=350, SONAR_WAIT_MS=3000;
constexpr float STOP_CM=60.0f, CLEAR_CM=65.0f, MANUAL_STOP_CM=15.0f;
constexpr uint32_t MANUAL_LEASE_MS=2500, RIGHT_TURN_MS=350;
constexpr unsigned MAX_TURNS=12; // safety cap; tune turn time on actual chassis
constexpr uint32_t SENSOR_MAX_AGE=300, STREAM_MAX_AGE=2500;
const char* AP_NAME="REDACTED";
const char* AP_PASS="REDACTED"; // change before use
const char* ROUTER_SSID="REDACTED"; // optional: use trusted existing Wi-Fi instead of AP
const char* ROUTER_PASS="REDACTED";

SemaphoreHandle_t motorLock, dataLock;
httpd_handle_t controlServer=nullptr, streamServer=nullptr;
String movement="stop", telemetry="{}";
uint32_t motorDeadline=0;
bool manualContinuous=false;
const char* BUILD="ROVER-V9-FIXED";
esp_err_t cameraError=ESP_FAIL;
unsigned cameraPID=0;
bool cameraOK=false, busReady=false;
std::atomic<bool> lcdReady{false};
std::atomic<uint32_t> lcdFailures{0}, lcdRecoveries{0};
std::atomic<uint8_t> lcdAddressReported{0};
String lcdLast[2];
bool streamStarted=false, networkOK=false, sensorSampled=false, bootReady=false;
uint32_t networkAt=0, lastFrameAt=0, frameCount=0, frameErrors=0;
bool streamHealthy=false;
unsigned turns=0;
uint32_t lastValidRangeAt=0, rangeSequence=0, recheckSequence=0, controlRevision=0, rangeStartedAt=0;
unsigned sonarMisses=0;
String lastCommand="boot";
// Shared safety state: access under motorLock, except before tasks start.
bool automatic=false, rangeOK=false, metalNow=false, tempNow=false, expOK=false;
bool expInitialized=false;
bool estop=false; float distanceCM=0; uint32_t rangeAt=0, autoUntil=0, turnUntil=0, sensorsAt=0, recheckAt=0;
bool turning=false, buzzerOn=false, rechecking=false;
String status="STARTUP";
uint8_t lcdAddr=0x27;

// Must be called with motorLock held, except before tasks start.
void stopLocked(){
  if(movement=="backward") digitalWrite(B,LOW);
  digitalWrite(A,LOW); digitalWrite(C,LOW); digitalWrite(B,LOW);
  movement="stop"; motorDeadline=0; manualContinuous=false;
}
void cancelAutoLocked(){automatic=false;turning=false;rechecking=false;turns=0;stopLocked();}
bool freshRangeLocked(){return rangeOK && millis()-rangeAt<=RANGE_MAX_AGE;}
bool freshSensorsLocked(){return sensorSampled && millis()-sensorsAt<=SENSOR_MAX_AGE;}
bool freshNetworkLocked(){return networkOK && millis()-networkAt<=1000;}
bool freshVideoLocked(){return streamHealthy && millis()-lastFrameAt<=STREAM_MAX_AGE;}
bool motionSafeLocked(const String& cmd){
  if(pendingProfile || estop || !cameraOK || !freshNetworkLocked() || (USE_EXP && !expOK) ||
     ((USE_EXP||USE_METAL) && !freshSensorsLocked()) || (USE_METAL && metalNow)) return false;
  if(cmd=="forward" && USE_ULTRA && freshRangeLocked() && distanceCM<=(automatic?STOP_CM:MANUAL_STOP_CM))return false;
  return true;
}
void driveLocked(const String& cmd, unsigned duration){
  stopLocked();
  if(cmd=="forward"){digitalWrite(A,HIGH);digitalWrite(C,HIGH);}
  else if(cmd=="backward"){digitalWrite(B,HIGH);}
  else if(cmd=="left"){digitalWrite(C,HIGH);}
  else if(cmd=="right"){digitalWrite(A,HIGH);}
  else return;
  movement=cmd; motorDeadline=millis()+duration;
}
// One task owns autonomous phase timing and safety deadlines.
void autoStepLocked();
void watchStepLocked(){
  if(estop){cancelAutoLocked();status="EMERGENCY_STOP";return;}
  if(automatic){autoStepLocked();return;}
  if(movement!="stop" && !motionSafeLocked(movement)){stopLocked();status="MANUAL_OBSTACLE_OR_SAFETY";}
  else if(movement!="stop" && (int32_t)(millis()-motorDeadline)>=0){
    bool wasContinuous=manualContinuous;stopLocked();status=wasContinuous?"MANUAL_LINK_LOST":"MANUAL_TIMEOUT";
  }
}
void motorWatch(void*){
  for(;;){xSemaphoreTake(motorLock,portMAX_DELAY);watchStepLocked();xSemaphoreGive(motorLock);vTaskDelay(pdMS_TO_TICKS(10));}
}

bool initCamera(){
  camera_config_t c={};
  c.ledc_channel=LEDC_CHANNEL_0; c.ledc_timer=LEDC_TIMER_0;
  c.pin_d0=5; c.pin_d1=18; c.pin_d2=19; c.pin_d3=21;
  c.pin_d4=36; c.pin_d5=39; c.pin_d6=34; c.pin_d7=35;
  c.pin_xclk=0; c.pin_pclk=22; c.pin_vsync=25; c.pin_href=23;
  c.pin_sccb_sda=26; c.pin_sccb_scl=27; c.pin_pwdn=32; c.pin_reset=-1;
  c.xclk_freq_hz=20000000; c.pixel_format=PIXFORMAT_RGB565;
  c.frame_size=FRAMESIZE_QQVGA; // 160x120: proven by your snapshot test
  c.jpeg_quality=15; c.fb_count=1;
  c.fb_location=psramFound()?CAMERA_FB_IN_PSRAM:CAMERA_FB_IN_DRAM;
  c.grab_mode=CAMERA_GRAB_WHEN_EMPTY;
  cameraError=esp_camera_init(&c);
  if(cameraError!=ESP_OK)return false;
  sensor_t* sensor=esp_camera_sensor_get();
  if(sensor)cameraPID=sensor->id.PID;
  return true;
}

// Common PCF8574 backpack mapping: P0 RS, P1 RW, P2 E, P3 BL, P4..P7 D4..D7.
// Choose the I2C controller not used by the camera SCCB build.
void lcdWrite(uint8_t x){if(!lcdReady)return;LCD_BUS.beginTransmission(lcdAddr);LCD_BUS.write(x|8);if(LCD_BUS.endTransmission()!=0){lcdReady=false;++lcdFailures;}}
void lcdNibble(uint8_t x){lcdWrite(x);lcdWrite(x|4);delayMicroseconds(2);lcdWrite(x);delayMicroseconds(50);}
void lcdByte(uint8_t x,bool data=false){uint8_t rs=data?1:0;lcdNibble((x&0xf0)|rs);lcdNibble((x<<4)|rs);}
bool initBus(){
  if(!LCD_BUS.begin(LCD_SDA,LCD_SCL,50000))return false;
  LCD_BUS.setTimeOut(15);return true;
}
bool initLCD(){
  lcdReady=false;
  if(!busReady)return false;
  bool found=false;
  const uint8_t addresses[]={0x27,0x3f,0x20,0x21,0x22,0x23,0x24,0x25,0x26,0x38,0x39,0x3a,0x3b,0x3c,0x3d,0x3e};
  if(LCD_FIXED_ADDR){LCD_BUS.beginTransmission(LCD_FIXED_ADDR);found=LCD_BUS.endTransmission()==0;lcdAddr=LCD_FIXED_ADDR;}
  else for(uint8_t addr:addresses){
    LCD_BUS.beginTransmission(addr);if(LCD_BUS.endTransmission()==0){lcdAddr=addr;found=true;break;}
  }
  if(!found){++lcdFailures;return false;}
  lcdAddressReported=lcdAddr;lcdLast[0]="";lcdLast[1]="";
  lcdReady=true;delay(50); lcdNibble(0x30);delay(5);lcdNibble(0x30);delayMicroseconds(150);lcdNibble(0x30);lcdNibble(0x20);
  lcdByte(0x28);lcdByte(0x0c);lcdByte(0x06);lcdByte(0x01);delay(3);return lcdReady;
}
void lcdLine(uint8_t row,const String& line){
  String padded=line.substring(0,16);while(padded.length()<16)padded+=' ';
  if(!lcdReady||lcdLast[row]==padded)return;
  lcdByte(row?0xc0:0x80);for(int i=0;i<16&&lcdReady;i++)lcdByte(padded[i],true);
  if(lcdReady)lcdLast[row]=padded;
}
// Temperature input remains on the existing pin; no expander attached.
void sampleSensors(){
  bool temp=USE_TEMP && digitalRead(TEMP_PIN)==(TEMP_ACTIVE_LOW?LOW:HIGH);
  xSemaphoreTake(motorLock,portMAX_DELAY);
  expOK=true;tempNow=temp;metalNow=false;sensorsAt=millis();sensorSampled=true;buzzerOn=false;
  xSemaphoreGive(motorLock);
}
void sampleRange(){
  uint32_t started=millis();
  digitalWrite(TRIG_PIN,LOW);delayMicroseconds(3);digitalWrite(TRIG_PIN,HIGH);
  delayMicroseconds(10);digitalWrite(TRIG_PIN,LOW);
  unsigned long us=pulseIn(ECHO_PIN,HIGH,25000UL);
  float d=us*0.0343f/2.0f;bool valid=us>0&&d>=2&&d<=400;
  xSemaphoreTake(motorLock,portMAX_DELAY);
  rangeOK=valid;distanceCM=d;rangeAt=millis();rangeStartedAt=started;++rangeSequence;
  if(valid){lastValidRangeAt=rangeAt;sonarMisses=0;}else{++sonarMisses;}
  if(!valid && automatic){stopLocked();turning=false;rechecking=true;recheckSequence=rangeSequence;recheckAt=rangeAt;status="AUTO_WAIT_ECHO";}
  else if(valid && d<=(automatic?STOP_CM:MANUAL_STOP_CM) && movement=="forward"){stopLocked();status=automatic?"OBSTACLE_STOP":"MANUAL_OBSTACLE_STOP";}
  xSemaphoreGive(motorLock);
}
// Called by motorWatch under motorLock. No I2C, HTTP or pulseIn here.
void autoStepLocked(){
  if(!automatic)return;
  if((int32_t)(millis()-autoUntil)>=0){cancelAutoLocked();status="AUTO_LINK_LOST";return;}
  if(!motionSafeLocked("right")){cancelAutoLocked();status="AUTO_SAFETY_STOP";return;}
  if(!freshRangeLocked()){
    stopLocked();turning=false;rechecking=true;recheckSequence=rangeSequence;recheckAt=millis();
    if(millis()-lastValidRangeAt>=SONAR_WAIT_MS){cancelAutoLocked();status="AUTO_NO_ECHO_TIMEOUT";}
    else status="AUTO_WAIT_ECHO";
    return;
  }
  if(turning){
    if((int32_t)(millis()-turnUntil)>=0){stopLocked();turning=false;rechecking=true;recheckSequence=rangeSequence;recheckAt=millis();status="RECHECK";}
    else if(movement!="right"){cancelAutoLocked();status="AUTO_TURN_INTERRUPTED";}
    return;
  }
  if(rechecking && (rangeSequence==recheckSequence || (int32_t)(rangeStartedAt-recheckAt)<0)){stopLocked();return;}
  if(distanceCM<=STOP_CM || (rechecking && distanceCM<CLEAR_CM)){
    if(turns>=MAX_TURNS){cancelAutoLocked();status="AUTO_BLOCKED";return;}
    ++turns;rechecking=false;turning=true;turnUntil=millis()+RIGHT_TURN_MS;status="AVOIDING_RIGHT";
    driveLocked("right",RIGHT_TURN_MS);return;
  }
  rechecking=false;turns=0;status="AUTO_FORWARD";
  if(movement!="forward")driveLocked("forward",AUTO_LEASE_MS);
}
// Test wrapper; runtime calls autoStepLocked only through the motor watchdog.
void autoStep(){xSemaphoreTake(motorLock,portMAX_DELAY);autoStepLocked();xSemaphoreGive(motorLock);}

// Dashboard encoded as standard adjacent C++ strings for Arduino Cloud.
const char PAGE[] PROGMEM =
  "<!doctype html><html><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,i"
  "nitial-scale=1\"><title>Explorer Rover V9</title><style>\nbody{background:#101822;color:#f0f4f8;font:1"
  "6px system-ui;margin:20px auto;max-width:740px;padding:0 12px}img{width:100%;background:#222;border-"
  "radius:12px}button{padding:15px;margin:4px;border:0;border-radius:8px;font:inherit;touch-action:mani"
  "pulation}button:disabled{opacity:.45}.pad,.cards{display:grid;grid-template-columns:repeat(3,1fr);ga"
  "p:6px}.cards{grid-template-columns:repeat(2,1fr)}.tile{background:#202c3b;padding:12px;border-radius"
  ":8px;overflow-wrap:anywhere}.tile small{display:block;color:#a9becd}.stop{background:#b92e3c;color:w"
  "hite}pre{white-space:pre-wrap}a{color:#a7d8ff}input{width:96%;padding:8px;box-sizing:border-box}butt"
  "on.active{background:#238454;color:white}</style></head><body><h2>EXPLORER ROVER V9 - GC2145</h2><im"
  "g id=\"cam\" alt=\"Camera stream\"><p><button id=\"video\">Reconnect video</button><button id=\"pause\">Rele"
  "ase video for Python</button></p><p>Tap a direction once; drive continues until STOP, safety stop, o"
  "r connection loss. Manual forward guard: 15 cm. Auto: right turns at 60 cm; resume at 65 cm after tu"
  "rns. Keep the rover in sight and motor-power switch within reach.</p><div class=\"pad\"><span></span><"
  "button class=\"motion\" data-cmd=\"forward\" disabled>Forward</button><span></span><button class=\"motion"
  "\" data-cmd=\"left\" disabled>Left</button><button id=\"stop\" class=\"stop\">STOP</button><button class=\"m"
  "otion\" data-cmd=\"right\" disabled>Right</button><span></span><button class=\"motion\" data-cmd=\"backwar"
  "d\" disabled>Reverse</button><span></span></div><p><button id=\"manual\">Manual</button><button id=\"aut"
  "o\" disabled>Automatic</button><button id=\"estop\" class=\"stop\">EMERGENCY STOP</button><button id=\"res"
  "et\" disabled>Reset stop</button></p><p id=\"message\" role=\"status\"></p><div class=\"cards\" id=\"cards\">"
  "</div><p>Python / Flask camera URL:</p><input id=\"streamURL\" readonly><button id=\"copyURL\">Select UR"
  "L</button><p><small>Auto requires live sonar and control heartbeat, not a video client. One camera c"
  "lient at a time. Release browser video before opening Python. Metal detector and built-in buzzer are"
  " standalone, not monitored by the ESP32.</small></p><details><summary>Raw telemetry</summary><pre id"
  "=\"data\"></pre></details><script>\nconst el=id=>document.getElementById(id);\nconst cam=el('cam'),msg=e"
  "l('message'),data=el('data'),cards=el('cards'),auto=el('auto'),reset=el('reset');\nconst motionButton"
  "s=Array.from(document.querySelectorAll('.motion'));\nlet wanted='',busy=false,hbBusy=false,epoch=0,st"
  "ate=null,lastSeen=0,stopPending=0,startedAt=0,videoPaused=false, minRevision=0,wantedRevision=0;\ncon"
  "st url='http://'+location.hostname+':81/stream';el('streamURL').value=url;el('copyURL').onclick=()=>"
  "el('streamURL').select();\nconst show=v=>{msg.textContent=v;};\nconst applyReply=j=>{if(typeof j.contr"
  "ol_revision==='number'&&j.control_revision>=minRevision){minRevision=j.control_revision;state=Object"
  ".assign({},state||{},j);lastSeen=Date.now();}};\nconst refresh=()=>{const valid=state&&Date.now()-las"
  "tSeen<1800;const blocked=!valid||!state.camera_ready||!state.network_ready||state.emergency;motionBu"
  "ttons.forEach(b=>{b.disabled=!!blocked||busy||stopPending>0||wanted==='autonomous'||(state&&state.mo"
  "de==='autonomous');b.classList.toggle('active',!!state&&state.movement===b.dataset.cmd);});auto.disa"
  "bled=!!blocked||busy||stopPending>0||wanted==='autonomous'||!state.auto_available;reset.disabled=!va"
  "lid||busy||stopPending>0||!state.emergency;el('manual').classList.toggle('active',!!valid&&state.mod"
  "e==='manual');auto.classList.toggle('active',!!valid&&state.mode==='autonomous');};\nconst getJSON=as"
  "ync(url,opts={})=>{const ac=new AbortController();const timer=setTimeout(()=>ac.abort(),1200);try{co"
  "nst r=await fetch(url,Object.assign({},opts,{signal:ac.signal}));return await r.json();}finally{clea"
  "rTimeout(timer);}};\nconst request=(command,continuous=false,revision=minRevision)=>getJSON('/api/com"
  "mand',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({command:comman"
  "d,duration_ms:500,continuous:continuous,expected_revision:revision})});\nconst halt=async(command='st"
  "op')=>{++epoch;wanted='';++stopPending;refresh();try{const j=await request(command);applyReply(j);sh"
  "ow(j.ok?'Accepted: '+command:(j.error||'Rejected'));}catch(e){show('Connection lost. Motor failsafe "
  "applies.');}finally{--stopPending;refresh();}};\nconst send=async(command)=>{if(busy||stopPending)ret"
  "urn;const token=++epoch;busy=true;wanted='';refresh();try{const motion=['forward','backward','left',"
  "'right'].includes(command);const j=await request(command,motion);if(token!==epoch){if(command!=='res"
  "et')await halt('stop');return;}applyReply(j);if(j.ok&&(motion||command==='autonomous')){wanted=comma"
  "nd;wantedRevision=minRevision;startedAt=Date.now();}show(j.ok?'Accepted: '+command:(j.error||'Reject"
  "ed'));}catch(e){wanted='';show('Connection lost. Motor failsafe applies.');}finally{busy=false;refre"
  "sh();}};\nconst reconnect=()=>{videoPaused=false;cam.src=url+'?t='+Date.now();};\ncam.onerror=()=>{if("
  "!videoPaused){show('Video unavailable. Use Reconnect video.');}};\nel('video').onclick=reconnect;el('"
  "pause').onclick=()=>{videoPaused=true;cam.removeAttribute('src');show('Video released. Open the stre"
  "am in Python.');};el('stop').onclick=()=>halt('stop');el('estop').onclick=()=>halt('estop');el('manu"
  "al').onclick=()=>halt('manual');reset.onclick=()=>send('reset');auto.onclick=()=>send('autonomous');"
  "motionButtons.forEach(b=>b.onclick=()=>send(b.dataset.cmd));\nsetInterval(async()=>{if(!wanted||hbBus"
  "y||busy||stopPending)return;const token=epoch;hbBusy=true;try{const j=await request(wanted==='autono"
  "mous'?'heartbeat':'manual_heartbeat',false,wantedRevision);if(token===epoch){applyReply(j);if(!j.ok)"
  "{wanted='';show(j.error||'Drive stopped');}}}catch(e){if(token===epoch){show('Heartbeat retrying; ro"
  "ver stops if link expires.');}}finally{hbBusy=false;refresh();}},350);\nconst tile=(k,v)=>{const div="
  "document.createElement('div');div.className='tile';const a=document.createElement('small'),b=documen"
  "t.createElement('b');a.textContent=k;b.textContent=v==null?'--':v;div.appendChild(a);div.appendChild"
  "(b);cards.appendChild(div);};\nconst update=async()=>{const token=epoch;try{const j=await getJSON('/a"
  "pi/telemetry',{cache:'no-store'});if(token!==epoch||(typeof j.control_revision==='number'&&j.control"
  "_revision<minRevision))return;state=j;if(typeof j.control_revision==='number')minRevision=j.control_"
  "revision;lastSeen=Date.now();data.textContent=JSON.stringify(j,null,2);if(wanted&&typeof j.control_r"
  "evision==='number'&&j.control_revision!==wantedRevision){wanted='';show('Control changed by another "
  "command.');}if(wanted&&Date.now()-startedAt>2500&&(wanted==='autonomous'?j.mode!=='autonomous':!j.ma"
  "nual_continuous)){wanted='';show('Drive stopped: '+j.status);}cards.textContent='';for(const item of"
  " [['Camera',j.camera_ready?'Ready (RGB565)':'Failed '+j.camera_error],['Video',j.video_recent?'Strea"
  "ming':'No recent frame'],['Frames sent',j.frames_sent],['Mode',j.mode==='autonomous'?'AUTOMATIC':'MA"
  "NUAL'],['Movement',j.movement],['Distance',j.distance_cm==null?'No valid echo':j.distance_cm.toFixed"
  "(1)+' cm'],['Temperature',j.temperature_status],['Metal','Standalone / unmonitored'],['Buzzer','Buil"
  "t-in detector / unmonitored'],['LCD',j.lcd_ready?'Responding':'Retrying / check wiring'],['Safety',j"
  ".status],['Last command',j.last_command],['Sonar missed echoes',j.sonar_misses],['Right turns',j.aut"
  "o_right_turns],['LCD I2C address',j.lcd_address?'0x'+j.lcd_address.toString(16):'Not found'],['LCD e"
  "rrors',j.lcd_errors],['LCD recoveries',j.lcd_recoveries]])tile(item[0],item[1]);}catch(e){if(token!="
  "=epoch)return;state=null;cards.textContent='Disconnected / telemetry unavailable';}finally{refresh()"
  ";setTimeout(update,500);}};\ndocument.addEventListener('visibilitychange',()=>{if(document.hidden)hal"
  "t('stop');});window.addEventListener('pagehide',()=>{wanted='';});reconnect();update();\n</script></b"
  "ody></html>";

esp_err_t jsonReply(httpd_req_t* req,const char* text,const char* status){
  httpd_resp_set_status(req,status);httpd_resp_set_type(req,"application/json");httpd_resp_set_hdr(req,"Cache-Control","no-store");return httpd_resp_sendstr(req,text);
}
esp_err_t rootHandler(httpd_req_t* req){httpd_resp_set_type(req,"text/html; charset=utf-8");httpd_resp_set_hdr(req,"Cache-Control","no-store");return httpd_resp_sendstr(req,PAGE);}
esp_err_t dataHandler(httpd_req_t* req){xSemaphoreTake(dataLock,portMAX_DELAY);String copy=telemetry;xSemaphoreGive(dataLock);return jsonReply(req,copy.c_str(),"200 OK");}
// Pure command state transition, called under motorLock.
const char* applyCommandLocked(const String& cmd,int ms){
  const char* error=nullptr;
  bool motion=cmd=="forward"||cmd=="backward"||cmd=="left"||cmd=="right";
  if(cmd!="heartbeat" && cmd!="manual_heartbeat"){++controlRevision;lastCommand=cmd;}
  if(cmd=="stop"||cmd=="manual"){cancelAutoLocked();status=estop?"EMERGENCY_STOP":"STOPPED";}
  else if(cmd=="estop"){estop=true;cancelAutoLocked();status="EMERGENCY_STOP";}
  else if(cmd=="reset"){if(pendingProfile)return "Profile change pending";cancelAutoLocked();estop=false;status="STOPPED";}
  else if(cmd=="manual_heartbeat"){
    if(!automatic && manualContinuous && movement!="stop" && !estop && (int32_t)(millis()-motorDeadline)<0 && motionSafeLocked(movement))motorDeadline=millis()+MANUAL_LEASE_MS;
    else {if(manualContinuous){stopLocked();status=estop?"EMERGENCY_STOP":"MANUAL_LINK_LOST";}error="Continuous manual drive not active";}
  }else if(cmd=="heartbeat"){
    if(automatic && !estop && (int32_t)(millis()-autoUntil)<0 && motionSafeLocked("right"))autoUntil=millis()+AUTO_LEASE_MS;
    else{if(automatic){cancelAutoLocked();status=estop?"EMERGENCY_STOP":"AUTO_SAFETY_STOP";}error="Automatic not active";}
  }else if(cmd=="autonomous"){
    cancelAutoLocked();
    if(!USE_ULTRA||!freshRangeLocked()||!motionSafeLocked("right")){status=estop?"EMERGENCY_STOP":"AUTO_UNAVAILABLE";error="Auto unavailable: check safe sonar and safety status";}
    else{automatic=true;autoUntil=millis()+AUTO_LEASE_MS;status="AUTO_START";}
  }else if(motion){
    cancelAutoLocked();
    if(!cameraOK||!motionSafeLocked(cmd)){status=estop?"EMERGENCY_STOP":"MOTION_BLOCKED";error=(cmd=="forward"&&freshRangeLocked()&&distanceCM<=MANUAL_STOP_CM)?"Manual forward blocked: obstacle within 15 cm":"Motion blocked: check safety and network";}
    else if(ms==-2){driveLocked(cmd,MANUAL_LEASE_MS);manualContinuous=true;status="MANUAL_CONTINUOUS";}
    else if(ms>0){driveLocked(cmd,constrain(ms,1,500));status="MANUAL";}
    else error="Duration must be positive";
  }
  else error="Invalid command";
  return error;
}
esp_err_t commandHandler(httpd_req_t* req){
  char origin[128];
  if(httpd_req_get_hdr_value_len(req,"Origin")>0){
    char host[100];
    if(httpd_req_get_hdr_value_str(req,"Origin",origin,sizeof(origin))!=ESP_OK || httpd_req_get_hdr_value_str(req,"Host",host,sizeof(host))!=ESP_OK || String(origin)!=String("http://")+host) return jsonReply(req,"{\"ok\":false,\"error\":\"Origin rejected\"}","403 Forbidden");
  }
  char type[64];if(httpd_req_get_hdr_value_str(req,"Content-Type",type,sizeof(type))!=ESP_OK || !String(type).startsWith("application/json"))return jsonReply(req,"{\"ok\":false,\"error\":\"JSON required\"}","400 Bad Request");
  if(req->content_len==0 || req->content_len>256) return jsonReply(req,"{\"ok\":false,\"error\":\"Invalid body length\"}","400 Bad Request");
  char buf[257];size_t used=0;
  while(used<req->content_len){int n=httpd_req_recv(req,buf+used,req->content_len-used);if(n<=0)return ESP_FAIL;used+=n;}buf[used]=0;
  JsonDocument doc;if(deserializeJson(doc,buf))return jsonReply(req,"{\"ok\":false,\"error\":\"Invalid JSON\"}","400 Bad Request");
  String cmd=doc["command"]|"";
  bool motion=cmd=="forward"||cmd=="backward"||cmd=="left"||cmd=="right";
  if(cmd=="auto")cmd="autonomous";
  if(!motion && cmd!="stop" && cmd!="manual" && cmd!="autonomous" && cmd!="heartbeat" && cmd!="estop" && cmd!="reset" && cmd!="manual_heartbeat")return jsonReply(req,"{\"ok\":false,\"error\":\"Invalid command\"}","400 Bad Request");
  int ms=doc["duration_ms"]|500;
  if(ms<0)return jsonReply(req,"{\"ok\":false,\"error\":\"Invalid duration\"}","400 Bad Request");
  if(motion && (doc["continuous"]|false))ms=-2;
  xSemaphoreTake(motorLock,portMAX_DELAY);
  const char* error=nullptr;
  // Reject a stale start or renewal from this website after another explicit command.
  // STOP/manual/estop/reset always retain priority; legacy Flask omits the revision.
  if((motion||cmd=="autonomous"||cmd=="heartbeat"||cmd=="manual_heartbeat") &&
      doc["expected_revision"].is<uint32_t>() && doc["expected_revision"].as<uint32_t>()!=controlRevision)
    error="Stale control request; select the mode again";
  else error=applyCommandLocked(cmd,ms);
  bool au=automatic, cont=manualContinuous, em=estop;String mov=movement, st=status;uint32_t rev=controlRevision;
  xSemaphoreGive(motorLock);
  JsonDocument r;r["ok"]=!error;if(error)r["error"]=error;r["mode"]=au?"autonomous":"manual";r["movement"]=mov;r["manual_continuous"]=cont;r["emergency"]=em;r["status"]=st;r["control_revision"]=rev;String out;serializeJson(r,out);return jsonReply(req,out.c_str(),error?"409 Conflict":"200 OK");
}
// One streaming client. Keep command server separate from software JPEG conversion.
esp_err_t streamHandler(httpd_req_t* req){
  if(!cameraOK)return httpd_resp_send_err(req,HTTPD_500_INTERNAL_SERVER_ERROR,"Camera unavailable");
  esp_err_t result=ESP_OK;
  httpd_resp_set_type(req,"multipart/x-mixed-replace; boundary=frame");
  httpd_resp_set_hdr(req,"Cache-Control","no-store");
  while(true){
    camera_fb_t* fb=esp_camera_fb_get();
    if(!fb){result=ESP_FAIL;break;}
    uint8_t* jpg=nullptr; size_t len=0;
    bool converted=frame2jpg(fb,75,&jpg,&len);
    esp_camera_fb_return(fb);
    if(!converted || !jpg || !len){free(jpg);result=ESP_FAIL;break;}
    char header[96];
    int n=snprintf(header,sizeof(header),"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %u\r\n\r\n",(unsigned)len);
    esp_err_t r=httpd_resp_send_chunk(req,header,n);
    if(r==ESP_OK)r=httpd_resp_send_chunk(req,(const char*)jpg,len);
    free(jpg);
    if(r==ESP_OK)r=httpd_resp_send_chunk(req,"\r\n",2);
    if(r!=ESP_OK){result=r;break;}
    xSemaphoreTake(motorLock,portMAX_DELAY);streamHealthy=true;lastFrameAt=millis();++frameCount;xSemaphoreGive(motorLock);
    vTaskDelay(pdMS_TO_TICKS(100)); // leave CPU time for control and sensors
  }
  xSemaphoreTake(motorLock,portMAX_DELAY);streamHealthy=false;++frameErrors;xSemaphoreGive(motorLock);
  return result;
}
void registerURI(httpd_handle_t server,const char* uri,httpd_method_t method,esp_err_t(*handler)(httpd_req_t*)){
  httpd_uri_t u={};u.uri=uri;u.method=method;u.handler=handler;httpd_register_uri_handler(server,&u);
}
void startServers(){
  httpd_config_t cfg=HTTPD_DEFAULT_CONFIG();cfg.server_port=80;cfg.stack_size=8192;cfg.recv_wait_timeout=2;cfg.send_wait_timeout=2;
  if(httpd_start(&controlServer,&cfg)==ESP_OK){registerURI(controlServer,"/",HTTP_GET,rootHandler);registerURI(controlServer,"/api/command",HTTP_POST,commandHandler);registerURI(controlServer,"/api/telemetry",HTTP_GET,dataHandler);}
  cfg.server_port=81;cfg.ctrl_port+=1;cfg.stack_size=12288;
  if(httpd_start(&streamServer,&cfg)==ESP_OK){registerURI(streamServer,"/stream",HTTP_GET,streamHandler);streamStarted=true;}
}
// LCD screen selection; every line fits the 16x2 panel. Alerts take priority.
void lcdPages(unsigned page,bool em,bool metal,bool exp,bool sampled,bool temp,bool au,bool range,float cm,const String& mov,bool alarm,String& l0,String& l1){
  char distText[24];snprintf(distText,sizeof(distText),"%.0f",(double)cm);
  if(em){l0="EMERGENCY STOP";l1="RESET REQUIRED";}
  else if(USE_METAL&&sampled&&exp&&metal){l0="METAL DETECTED!";l1="MOTORS STOPPED";}
  else if(USE_EXP&&(!exp||!sampled)){l0="SENSOR BUS ERROR";l1="MOTORS STOPPED";}
  else if(USE_ULTRA&&!range && page==2){l0="SONAR NO ECHO";l1="AUTO UNAVAILABLE";}
  else if(USE_ULTRA&&range&&cm<=(au?STOP_CM:MANUAL_STOP_CM)){l0="OBSTACLE NEAR";l1=String("DIST: ")+String(distText)+" cm";}
  else if(USE_TEMP&&!sampled){l0="TEMP SENSOR ERR";l1="CHECK SENSOR";}
  else if(USE_TEMP&&temp){l0="TEMP: HIGH";l1=USE_BUZZER?(alarm?"BUZZER: ON":"BUZZER: OFF"):"BUZZER: LOCAL";}
  else if(page==0){l0=au?"MODE: AUTO":"MODE: MANUAL";l1=String("MOTOR: ")+mov;}
  else if(page==1){l0="TEMP: NORMAL";l1=USE_METAL?"METAL: CLEAR":"METAL: LOCAL";}
  else {l0=USE_ULTRA&&range?String("DIST: ")+String(distText)+" cm":"DIST: DISABLED";l1=USE_BUZZER?(alarm?"BUZZER: ON":"BUZZER: OFF"):"BUZZER: LOCAL";}
}
void updateTelemetry(){
  xSemaphoreTake(motorLock,portMAX_DELAY);
  String mov=movement,st=status;bool au=automatic,em=estop,range=freshRangeLocked(),exp=expOK,temp=tempNow,metal=metalNow;float cm=distanceCM;bool video=freshVideoLocked(),net=freshNetworkLocked(),sampled=freshSensorsLocked();uint32_t frames=frameCount,errors=frameErrors;int pending=pendingProfile;bool continuous=manualContinuous;uint32_t rev=controlRevision, misses=sonarMisses, age=millis()-lastValidRangeAt;unsigned turnCount=turns;String command=lastCommand;
  xSemaphoreGive(motorLock);
  JsonDocument j;
  char errHex[16],pidHex[16];snprintf(errHex,sizeof(errHex),"0x%X",(unsigned)cameraError);snprintf(pidHex,sizeof(pidHex),"0x%X",cameraPID);
  j["firmware"]=BUILD;j["camera_error"]=errHex;j["camera_error_name"]=esp_err_to_name(cameraError);
  j["camera_pid"]=pidHex;j["camera_format"]="RGB565 -> software JPEG";j["psram_found"]=psramFound();
  j["ip_address"]=(WiFi.status()==WL_CONNECTED?WiFi.localIP():WiFi.softAPIP()).toString();
  j["stream_url"]=String("http://")+(WiFi.status()==WL_CONNECTED?WiFi.localIP():WiFi.softAPIP()).toString()+":81/stream";
  j["motor_gpio12_expected"]=(mov=="forward"||mov=="right")?1:0;
  j["motor_gpio2_expected"]=mov=="backward"?1:0;
  j["motor_gpio14_expected"]=(mov=="forward"||mov=="left")?1:0;
  j["hardware"]="ONBOARD";j["manual_continuous"]=continuous;j["mode"]=au?"autonomous":"manual";j["movement"]=mov;j["camera_ready"]=cameraOK;
  j["video_recent"]=video;j["stream_server"]=streamStarted;j["frames_sent"]=frames;j["stream_disconnects_or_errors"]=errors;j["network_ready"]=net;
  j["auto_available"]=!pending&&USE_ULTRA&&range&&cameraOK&&net&&!em&&(!USE_EXP||(exp&&sampled))&&(!USE_METAL||(sampled&&!metal));j["emergency"]=em;j["status"]=st;
  if(USE_ULTRA&&range)j["distance_cm"]=cm;else j["distance_cm"]=nullptr;
  j["temperature_c"]=nullptr;j["temperature_status"]=!USE_TEMP?"DISABLED":(!sampled||(USE_EXP&&!exp))?"SENSOR ERROR":temp?"HIGH":"NORMAL";
  if(USE_METAL&&sampled&&(!USE_EXP||exp))j["metal_detected"]=metal;else j["metal_detected"]=nullptr;
  j["buzzer_enabled"]=USE_BUZZER;if(USE_BUZZER&&exp&&sampled)j["buzzer_on"]=buzzerOn;else j["buzzer_on"]=nullptr;
  j["lcd_ready"]=lcdReady.load();j["lcd_address"]=int(lcdAddressReported.load());j["lcd_errors"]=lcdFailures.load();j["lcd_recoveries"]=lcdRecoveries.load();j["control_revision"]=rev;j["last_command"]=command;j["sonar_misses"]=misses;j["last_valid_echo_age_ms"]=age;j["auto_right_turns"]=turnCount;j["sonar_enabled"]=USE_ULTRA;j["expander_enabled"]=USE_EXP;j["expander_ok"]=USE_EXP&&exp;j["temperature_enabled"]=USE_TEMP;j["metal_enabled"]=USE_METAL;
  j["metal_status"]=!USE_METAL?"STANDALONE - NOT MONITORED":!sampled?"SENSOR ERROR":metal?"DETECTED":"CLEAR";
  String out;serializeJson(j,out);xSemaphoreTake(dataLock,portMAX_DELAY);telemetry=out;xSemaphoreGive(dataLock);
}
// LCD I/O is isolated from sonar and motor timing. Recover after a transient NACK.
void lcdTask(void*){
  for(;;){
    if(!lcdReady){
      if(!busReady)busReady=initBus();
      if(busReady && initLCD()){++lcdRecoveries;}
      if(!lcdReady){if(busReady){LCD_BUS.end();busReady=false;}vTaskDelay(pdMS_TO_TICKS(2000));continue;}
    }
    xSemaphoreTake(motorLock,portMAX_DELAY);
    String mov=movement;bool au=automatic,em=estop,range=freshRangeLocked(),exp=expOK,temp=tempNow,metal=metalNow,sampled=freshSensorsLocked(),alarm=buzzerOn;float cm=distanceCM;
    xSemaphoreGive(motorLock);
    String l0,l1;lcdPages(millis()/3000%3,em,metal,exp,sampled,temp,au,range,cm,mov,alarm,l0,l1);
    lcdLine(0,l0);lcdLine(1,l1);
    vTaskDelay(pdMS_TO_TICKS(250));
  }
}
void sampleNetwork(){
  bool ok=WiFi.getMode()==WIFI_AP ? WiFi.softAPgetStationNum()>0 : WiFi.status()==WL_CONNECTED;
  xSemaphoreTake(motorLock,portMAX_DELAY);networkOK=ok;networkAt=millis();xSemaphoreGive(motorLock);
}
void setup(){
  pinMode(A,OUTPUT);pinMode(B,OUTPUT);pinMode(C,OUTPUT);stopLocked();
  motorLock=xSemaphoreCreateMutex();dataLock=xSemaphoreCreateMutex();
  if(!motorLock||!dataLock)return;
  if(xTaskCreate(motorWatch,"motor-watch",3072,nullptr,3,nullptr)!=pdPASS)return;
  Serial.begin(115200);Serial.println(BUILD);cameraOK=initCamera();
  if(USE_TEMP)pinMode(TEMP_PIN,INPUT);
  pinMode(TRIG_PIN,INPUT);pinMode(ECHO_PIN,INPUT);
  if(USE_METAL&&!USE_EXP)pinMode(METAL_PIN,INPUT); // verified driven signal; floating wire is not a valid sensor
  if(USE_BUZZER&&!USE_EXP){digitalWrite(BUZZER_PIN,BUZZER_ACTIVE_HIGH?LOW:HIGH);pinMode(BUZZER_PIN,OUTPUT);}
  if(USE_ULTRA){digitalWrite(TRIG_PIN,LOW);pinMode(TRIG_PIN,OUTPUT);pinMode(ECHO_PIN,INPUT);}
  if(strlen(ROUTER_SSID)){WiFi.persistent(false);WiFi.mode(WIFI_STA);WiFi.setHostname("esp32-rover");WiFi.begin(ROUTER_SSID,ROUTER_PASS);uint32_t t=millis();while(WiFi.status()!=WL_CONNECTED && millis()-t<15000)delay(100);}
  if(WiFi.status()!=WL_CONNECTED){WiFi.mode(WIFI_AP);if(!WiFi.softAP(AP_NAME,AP_PASS))return;Serial.println(WiFi.softAPIP());}else Serial.println(WiFi.localIP());
  Serial.printf("Camera ready: %d, error: 0x%X, PID: 0x%X\n",cameraOK,(unsigned)cameraError,cameraPID);
  if(USE_LCD){Serial.flush();Serial.end();busReady=initBus();lcdReady=initLCD();
    if(xTaskCreate(lcdTask,"lcd-task",4096,nullptr,1,nullptr)!=pdPASS){lcdReady=false;++lcdFailures;}}
  
  if(USE_ULTRA)sampleRange();sampleSensors();
  sampleNetwork();startServers();updateTelemetry();bootReady=true;
}
void loop(){
  if(!bootReady){delay(100);return;}
  static uint32_t lastRange=0,lastSensors=0,lastData=0,lastNet=0;
  if(millis()-lastNet>=100){lastNet=millis();sampleNetwork();}
  if(USE_ULTRA&&millis()-lastRange>=80){lastRange=millis();sampleRange();}
  if(millis()-lastSensors>=80){lastSensors=millis();sampleSensors();}
  if(millis()-lastData>=250){lastData=millis();updateTelemetry();}
  if(!USE_LCD){static uint32_t lastLog=0;if(millis()-lastLog>=3000){lastLog=millis();Serial.printf("%s IP %s camera 0x%X\n",BUILD,(WiFi.status()==WL_CONNECTED?WiFi.localIP():WiFi.softAPIP()).toString().c_str(),(unsigned)cameraError);}}
  delay(5);
}