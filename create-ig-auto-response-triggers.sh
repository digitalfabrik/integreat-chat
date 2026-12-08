#!/usr/bin/env bash
# Generates Ruby code for the Zammad rails console that creates (or updates)
# one "Auto Response" trigger per region language.
#
# The English welcome message is built from the region name and the URLs of the
# English "What is Frag Integreat" and emergencies pages, then translated into
# all region languages. Missing arguments are asked for interactively.
#
# Usage: ./create-ig-auto-response-triggers.sh [region_slug] [region_name] [frag_integreat_url] [emergencies_url] > triggers.rb
set -euo pipefail

region=${1:-}
region_name=${2:-}
frag_url=${3:-}
emergency_url=${4:-}

ask() {
    local -n var=$1
    while [ -z "$var" ]; do
        read -r -p "$2: " var </dev/tty
    done
}

ask region "Region slug (e.g. minden-luebbecke)"
ask region_name "Region name (e.g. Minden-Lübbecke)"
ask frag_url "Frag Integreat URL (English page)"
ask emergency_url "Emergencies URL (English page)"

msg=$(jq -nr --arg n "$region_name" --arg f "$frag_url" --arg e "$emergency_url" \
    '"Welcome to <a href=\"\($f | @html)\">Frag Integreat</a>, your automatic assistant for \($n | @html). I can help you to find answers to your questions in the Integreat content and provide short summaries. Please read the linked pages for verification. I cannot help in <a href=\"\($e | @html)\">emergencies</a>."')

echo "Message: $msg" >&2

payload=$(jq -nc --arg r "$region" --arg m "$msg" '{source_language:"en",region:$r,message:$m}')
resp=$(curl -sf -X POST https://igchat-inference.tuerantuer.org/translate/message_to_region_languages/ \
    -d "$payload" -H 'Content-Type: application/json')

translations=$(echo "$resp" | jq -c --arg r "$region" \
    '[.translations[] | {language, region: $r, body: .translation}]')

if [ "$(echo "$translations" | jq 'length')" -eq 0 ]; then
    echo "No translations returned for region '$region'" >&2
    exit 1
fi

echo "Generated triggers for: $(echo "$translations" | jq -r '[.[].language] | join(", ")')" >&2

cat <<RUBY
require "json"

UserInfo.current_user_id = 1

new_state_id = Ticket::State.find_by(name: "new").id.to_s

translations = JSON.parse(<<'TRANSLATIONS_JSON')
$translations
TRANSLATIONS_JSON

translations.each do |t|
  lang   = t["language"]
  region = t["region"]
  name   = "Auto Response #{lang.upcase} | #{region}"

  trigger = Trigger.find_or_initialize_by(name: name)
  trigger.assign_attributes(
    condition: {
      "ticket.state_id" => {
        "operator" => "is",
        "value"    => [new_state_id],
      },
      "ticket.action" => {
        "operator" => "is",
        "value"    => "update",
      },
      "article.subject" => {
        "operator" => "contains not",
        "value"    => "automatically generated message",
      },
      "ticket.language_slug" => {
        "operator" => "matches regex",
        "value"    => "^#{lang}\$",
      },
      "ticket.initial_response_sent" => {
        "operator" => "is",
        "value"    => false,
      },
      "ticket.region_slug" => {
        "operator" => "matches regex",
        "value"    => "^#{region}\$",
      },
    },
    perform: {
      "article.note" => {
        "body"     => t["body"],
        "internal" => "false",
        "subject"  => "automatically generated message",
      },
      "ticket.initial_response_sent" => {
        "value" => true,
      },
    },
    disable_notification:     true,
    note:                     "",
    activator:                "action",
    execution_condition_mode: "selective",
    active:                   true,
  )
  action = trigger.new_record? ? "created" : "updated"
  trigger.save!

  puts "Trigger \"#{name}\" #{action}."
end
RUBY
